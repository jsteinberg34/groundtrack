from __future__ import annotations

import functools
import http.client
import json
import socket
import threading
import urllib.request
import warnings
from urllib.parse import quote_plus
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from obspy import UTCDateTime
from obspy.clients.fdsn import Client
from obspy.clients.fdsn.header import FDSNNoDataException
from obspy.clients.fdsn.mass_downloader import (
    MassDownloader,
    RectangularDomain,
    Restrictions,
)

from .stations import (
    parse_stationxml_files,
    deduplicate_stations,
    filter_stations_by_track_distance,
)

from .providers import (
    AUTO,
    EXCLUDED_NETWORKS,
    PROVIDER_CONCURRENCY_LIMIT,
    resolve_providers,
    serves_waveforms,
    skipped_by_region,
    REGIONS_GENERATED_UTC,
)

from .processing import (
    process_box,
    DEFAULT_PRE_FILT_LOW,
    DEFAULT_WATER_LEVEL,
    DEFAULT_OUTPUT,
    DEFAULT_TAPER_PCT,
    DEFAULT_FREQMIN,
    DEFAULT_FREQMAX,
    DEFAULT_CORNERS,
    DEFAULT_ZEROPHASE,
)


# Location codes to try for each station, in order. MassDownloader matches them
# with fnmatch and keeps only the first pattern that hits, so a station with
# several locations still yields one channel and the usual codes win when
# present. The trailing "*" is the point: a station whose channels sit only at
# an unlisted code ("01" is common in regional networks; "02", "FB" and others
# occur) is otherwise dropped before download with nothing in the manifest to
# show it. Without "01" and "*" the Shenzhou-15 TIP-window run lost 40 of 639
# claimed stations, every one of them carrying HHZ only at location "01".
DEFAULT_LOCATION_PRIORITIES = ("", "00", "10", "20", "01", "*")


def _normalize_providers(providers):
    """
    Make sure providers are always in a clean list format.

    Why:
    Only provider *names* reach this point. ``resolve_providers`` rejects client
    objects outright, since this module builds and reuses its own clients keyed
    by name, so anything arriving here is already a string or is coerced to one.

    Client reuse happens later and elsewhere: ``_process_one_box`` hands
    ``MassDownloader`` the initialized ``Client`` objects from the run-level
    cache, which is what avoids re-running service discovery for every box.

    ``None`` and the "auto" sentinel are handled by the caller before this
    point; they are not provider names.
    """
    if providers is None:
        return []
    return [p if isinstance(p, str) else str(p) for p in providers]


def _count_files(path: Path, pattern: str) -> int:
    """
    Count files recursively underneath a folder.

    Why:
    We use this for quick bookkeeping, like:
        - checking whether a box already has downloaded content
        - recording how many files ended up on disk
    """
    return sum(1 for p in path.rglob(pattern) if p.is_file())


def _provider_station_query(
    client: Client,
    req: dict,
    channel_priorities: Sequence[str],
    level: str = "station",
):
    """
    Query one provider for station inventory inside one box.

    Why:
    This is the coarse discovery step. We are asking:
        "What stations exist in this box and this time window?"
    """
    return client.get_stations(
        starttime=UTCDateTime(req["t_start_utc"]),
        endtime=UTCDateTime(req["t_end_utc"]),
        minlatitude=req["lat_min"],
        maxlatitude=req["lat_max"],
        minlongitude=req["lon_min"],
        maxlongitude=req["lon_max"],
        channel=",".join(channel_priorities),
        level=level,
    )


def _query_provider(
    provider_name: str,
    client: Client,
    req: dict,
    channel_priorities: Sequence[str],
    inv_dir: Path,
) -> Path:
    """Worker: query one FDSN provider and write its StationXML to disk. Returns the xml_path."""
    inv = _provider_station_query(
        client=client,
        req=req,
        channel_priorities=channel_priorities,
        level="station",
    )
    xml_path = inv_dir / f"{provider_name}_stations.xml"
    inv.write(str(xml_path), format="STATIONXML")
    return xml_path


_STATIONXML_SUFFIX = "_stations.xml"


def _provider_from_stationxml(source_xml: str | Path | None) -> str | None:
    """
    Recover which provider reported a station, from the file it was parsed out of.

    Stage 1 writes one inventory file per provider as ``{provider}_stations.xml``
    and ``parse_stationxml_files`` already records ``source_xml`` on every row,
    so provenance is available without any new plumbing.
    """
    if not source_xml:
        return None
    name = Path(source_xml).name
    if name.endswith(_STATIONXML_SUFFIX):
        return name[: -len(_STATIONXML_SUFFIX)] or None
    return None


def _providers_by_station(station_rows: Iterable[dict]) -> dict[tuple[str, str], set[str]]:
    """
    Every provider that reported each station, before deduplication.

    Deduplication collapses a station to one row and so forgets that a second
    provider also had it. That fact is what decides whether the station is
    obtainable, since one of those providers may serve waveforms even if the
    other does not, so it has to be gathered from the raw rows.
    """
    by_station: dict[tuple[str, str], set[str]] = {}
    for row in station_rows:
        provider = _provider_from_stationxml(row.get("source_xml"))
        if provider is None:
            continue
        by_station.setdefault((row["network"], row["station"]), set()).add(provider)
    return by_station


def _drop_excluded_networks(station_rows: Iterable[dict]) -> tuple[list[dict], list[str]]:
    """
    Remove stations in reserved synthetic or test networks.

    ``SY`` is the FDSN-reserved code for synthetic seismograms and EARTHSCOPE
    serves thousands of them carrying real-looking coordinates. Nothing else in
    the pipeline would stop one passing the corridor filter and being processed
    as a candidate detection, so they are dropped at discovery, in every
    selection mode, including when the caller named the host provider itself.
    """
    kept: list[dict] = []
    dropped: list[str] = []
    for row in station_rows:
        if row["network"] in EXCLUDED_NETWORKS:
            dropped.append(f"{row['network']}.{row['station']}")
        else:
            kept.append(row)
    return kept, sorted(set(dropped))


def _split_obtainable(
    stations: Iterable[dict],
    providers_by_station: Mapping[tuple[str, str], set[str]],
) -> tuple[list[dict], list[str]]:
    """
    Separate stations some provider can actually serve from those none can.

    A station known only to a metadata-only provider (KAGSR, USP) must not be
    claimed: ``MassDownloader`` drops those providers entirely because it
    requires both a station and a dataselect service, so the claim could never
    be honoured, and the claim itself would stop any other box from trying. The
    station is still real and still reported, just under its own heading.
    """
    obtainable: list[dict] = []
    not_obtainable: list[str] = []
    for row in stations:
        key = (row["network"], row["station"])
        reporters = providers_by_station.get(key)
        # No provenance recorded (an explicitly supplied inventory, say) means
        # we cannot prove it unobtainable, so it keeps its normal path.
        if reporters is None or any(serves_waveforms(p) for p in reporters):
            obtainable.append(row)
        else:
            not_obtainable.append(f"{key[0]}.{key[1]}")
    return obtainable, sorted(set(not_obtainable))


# Upper bound on concurrent boxes. This bounds box count only, not the load on
# any provider: that is PROVIDER_CONCURRENCY_LIMIT, enforced per provider by
# _limit_concurrency() whatever max_workers is. Past a handful of workers the
# extra boxes mostly queue for the same providers' permits, so the cap stops an
# accidental max_workers=200 from spawning hundreds of threads for nothing. 10
# is not a measured threshold. Raising it is a deliberate act; see
# download_boxes().
MAX_WORKERS_CAP = 10


# Longest wait, in seconds, to open a connection to one address of a provider.
# A provider host can resolve to several addresses; when one never answers,
# the operating system gives up only after its own limit (75 s on macOS), and
# every request that tries it waits that long before reaching a working
# address. That stalled every slow benchmark run on 2026-12-27 (NRCAN). Past
# this limit the next address is tried. Only connecting is limited: once
# connected, a reply may take as long as the client's own timeout (ObsPy's
# 120 s), so a slow but working server is never cut off.
CONNECT_TIMEOUT_S = 10.0


# The address that last accepted a connection, per (host, port), for this
# process. A provider host can resolve to several addresses with one of them
# not answering (NRCAN on 2026-12-27); trying every address in DNS order would
# pay CONNECT_TIMEOUT_S on that one for every new connection, about 11 times a
# run. Trying the last address that worked first pays it once.
_PREFERRED_ADDRESS: dict = {}


def _open_socket(address, source_address=None):
    """
    Connect to (host, port), giving each address CONNECT_TIMEOUT_S, starting
    with the address that last worked for this host and port.
    """
    host, port = address[0], address[1]
    key = (host, port)
    preferred = _PREFERRED_ADDRESS.get(key)
    candidates = [preferred] if preferred is not None else []
    last_error = None
    for i in range(2):
        if i == 1:
            candidates = [(fam, typ, proto, sa) for fam, typ, proto, _, sa
                          in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
                          if (fam, typ, proto, sa) != preferred]
        for fam, typ, proto, sa in candidates:
            sock = None
            try:
                sock = socket.socket(fam, typ, proto)
                sock.settimeout(CONNECT_TIMEOUT_S)
                if source_address:
                    sock.bind(source_address)
                sock.connect(sa)
                _PREFERRED_ADDRESS[key] = (fam, typ, proto, sa)
                return sock
            except OSError as e:
                last_error = e
                if sock is not None:
                    sock.close()
                if (fam, typ, proto, sa) == preferred:
                    _PREFERRED_ADDRESS.pop(key, None)
    if last_error is not None:
        raise last_error
    raise OSError(f"getaddrinfo returned no addresses for {host}")


def _connect_limited(connection_cls):
    """An http.client connection class whose connect step gives up after CONNECT_TIMEOUT_S per address."""

    class Limited(connection_cls):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)

            def create(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, **kw):
                # Each address the host resolves to gets CONNECT_TIMEOUT_S, so a
                # dead one costs at most that, and only until another works.
                sock = _open_socket(address, source_address)
                # Then reads use the client's own timeout, unchanged.
                sock.settimeout(None if timeout is socket._GLOBAL_DEFAULT_TIMEOUT else timeout)
                return sock

            self._create_connection = create

    Limited.__name__ = f"ConnectLimited{connection_cls.__name__}"
    return Limited


_LimitedHTTPConnection = _connect_limited(http.client.HTTPConnection)
_LimitedHTTPSConnection = _connect_limited(http.client.HTTPSConnection)


class _LimitedHTTPHandler(urllib.request.HTTPHandler):
    handler_order = 499            # ahead of urllib's default HTTPHandler (500)

    def http_open(self, req):
        return self.do_open(_LimitedHTTPConnection, req)


class _LimitedHTTPSHandler(urllib.request.HTTPSHandler):
    handler_order = 499            # ahead of urllib's default HTTPSHandler (500)

    def https_open(self, req):
        return self.do_open(_LimitedHTTPSConnection, req, context=self._context)


def _new_client(provider_name: str):
    """
    Build an FDSN client whose connections give up on a dead address after
    CONNECT_TIMEOUT_S.

    Service discovery is deferred until the limited handlers are installed, so
    discovery's own requests get the same limit. Every later request (station
    queries, MassDownloader's availability, waveform and StationXML requests)
    goes through the client's opener and so does too.
    """
    client = Client(provider_name, _discover_services=False)
    opener = getattr(client, "_url_opener", None)
    if opener is not None:
        opener.add_handler(_LimitedHTTPHandler())
        opener.add_handler(_LimitedHTTPSHandler())
    discover = getattr(client, "_discover_services", None)
    if callable(discover):
        discover()
    return client


# Longest availability URL one download request may send, in bytes.
# MassDownloader asks each provider for availability with a GET whose station=
# and network= values list every code in the request, and providers reject a
# URL past their own length limit: KNMI and ORFEUS at about 2.2 KB (HTTP 403,
# reported by ObsPy as "Authentication failed"), EPOSFR about 4.1 KB (414),
# EarthScope about 7 KB (400), AUSPASS about 8.2 KB (414). MassDownloader then
# skips that provider for the whole box without failing the run. The FDSN web
# service specification caps request URIs at 2000 bytes, so a box whose
# estimated URL is longer is downloaded in parts that each fit.
MAX_REQUEST_URL_BYTES = 2000

# Bytes of an availability URL other than its network= and station= values.
# Measured with ObsPy 1.5.0's own URL builder for every provider in INVENTORY
# plus EARTHSCOPE: the longest (LMU) is 336 bytes with 19-character float
# bounds. The 400 used here also covers the longest float ObsPy can print
# (23 characters per bound, +16) and a base URL up to 48 bytes longer than
# LMU's, so the estimate is never below the real URL.
_URL_FIXED_OVERHEAD_BYTES = 400


# Every client method a run uses to reach a provider: get_stations for the
# inventory stage and MassDownloader's availability query, the bulk pair for
# MassDownloader's waveform and StationXML downloads. As of ObsPy 1.5.0
# MassDownloader calls nothing else; a test asserts that, because a method
# missing from this list would silently bypass the limit.
_GATED_CLIENT_METHODS = ("get_stations", "get_stations_bulk", "get_waveforms_bulk")


def _limit_concurrency(client, permits: threading.Semaphore):
    """
    Make every request through ``client`` take one of ``permits`` first.

    One client per provider is built per run and shared by every box and
    thread, so gating its request methods bounds the run's total in-flight
    requests to that provider, whatever max_workers and threads_per_client are.
    A request over the limit waits for a permit; it never fails because of it.

    Why the instance and not a subclass: tests substitute fakes by patching
    the module-level ``Client`` name, which a ``ThrottledClient(name)`` call
    would bypass, and a wrapping proxy fails MassDownloader's
    ``isinstance(..., Client)`` check and gets treated as a provider name.
    Replacing the methods on the instance keeps the object exactly what it was.

    The gate is reentrant per thread. ObsPy's gated methods can reach each
    other through ``self`` (``get_waveforms_bulk(attach_response=True)`` calls
    ``self.get_stations``), and taking a second permit while holding one would
    deadlock once every permit is held that way. The outer request has finished
    transferring by then, so a thread still has at most one request in flight.

    Methods the client does not define (test fakes) are left alone.
    """
    held = threading.local()

    def gate(method):
        @functools.wraps(method)
        def gated(*args, **kwargs):
            if getattr(held, "permit", False):
                return method(*args, **kwargs)
            with permits:
                held.permit = True
                try:
                    return method(*args, **kwargs)
                finally:
                    held.permit = False
        return gated

    for name in _GATED_CLIENT_METHODS:
        method = getattr(client, name, None)
        if method is not None:
            setattr(client, name, gate(method))
    return client


def _station_key(station: dict) -> tuple[str, str]:
    """
    Identity of one physical station, used for cross-box ownership.

    Matches the key deduplicate_stations() already uses, so "the same station"
    means the same thing whether we are collapsing duplicates within one box or
    across the whole run.
    """
    return (station["network"], station["station"])


def _has_waveform_file(wav_dir: Path, network: str, station: str) -> bool:
    """True if this box already has a waveform file for this station."""
    return any(wav_dir.glob(f"{network}.{station}.*.mseed"))


def _existing_station_keys(wav_dir: Path) -> set[tuple[str, str]]:
    """
    Station identities already on disk in this box, read back from filenames.

    Why this exists:
    ----------------
    A resumed run skips boxes that already hold data, so those boxes never go
    through discovery and never claim anything. Without reading their existing
    files back, every station they own would look unclaimed to their
    neighbours, which would download it a second time -- the exact duplication
    the claim mechanism exists to prevent, reintroduced on every resume.

    Files are named ``{network}.{station}.{location}.{channel}.mseed`` by
    _make_mseed_storage(), so the identity is recoverable without a network
    call. Location may be empty, giving five dot-separated fields either way.
    Anything not matching that shape is ignored rather than guessed at: a stray
    file would otherwise be claimed as a station that does not exist.
    """
    keys: set[tuple[str, str]] = set()
    for path in wav_dir.glob("*.mseed"):
        parts = path.name.split(".")
        if len(parts) == 5 and parts[0] and parts[1]:
            keys.add((parts[0], parts[1]))
    return keys


def _claim_stations(kept_stations, claimed: set, claim_lock) -> list[dict]:
    """
    Atomically take ownership of every station here that no other box has taken.

    Why this exists:
    ----------------
    Neighbouring boxes overlap in space and time, so the same physical station
    is routinely a candidate in two or three of them. Without a shared claim,
    each of those boxes downloads it again -- the same station, over nearly the
    same window, fetched two or three times.

    The check and the update must happen in one critical section. A box that
    checked, then downloaded, then recorded its claim would race with any box
    running alongside it: both would see the station as unclaimed and both
    would fetch it. Claiming up front is what makes that impossible.
    """
    with claim_lock:
        mine = [s for s in kept_stations if _station_key(s) not in claimed]
        claimed.update(_station_key(s) for s in mine)
    return mine


def _request_url_bytes(networks, codes) -> int:
    """Estimated availability URL length for one request, never below the real one."""
    return (
        _URL_FIXED_OVERHEAD_BYTES
        + len(quote_plus(",".join(sorted(networks))))
        + len(quote_plus(",".join(sorted(codes))))
    )


def _station_groups(stations, budget: int | None = None) -> list[list[dict]]:
    """
    Split a box's claimed stations into parts whose request URL any provider accepts.

    A box whose whole list fits the budget stays one part, so it is requested
    exactly as before. Larger boxes are sorted by network and station and cut
    into consecutive parts, a new part starting whenever the next station would
    push the estimated URL over the budget. Sorting keeps each part's network=
    list short too: ObsPy matches every listed network against every listed
    station, and fewer networks per part means fewer matches the box never
    claimed. A single station too long for the budget on its own still gets
    its own part.
    """
    budget = MAX_REQUEST_URL_BYTES if budget is None else budget
    stations = list(stations)
    if _request_url_bytes({s["network"] for s in stations}, {s["station"] for s in stations}) <= budget:
        return [stations]
    ordered = sorted(stations, key=lambda s: (s["network"], s["station"]))
    groups, current, nets, codes = [], [], set(), set()
    for s in ordered:
        if current and _request_url_bytes(nets | {s["network"]}, codes | {s["station"]}) > budget:
            groups.append(current)
            current, nets, codes = [], set(), set()
        current.append(s)
        nets.add(s["network"])
        codes.add(s["station"])
    groups.append(current)
    return groups


def _release_unwritten_claims(mine, wav_dir: Path, claimed: set, claim_lock) -> list[dict]:
    """
    Hand back claims for stations that never reached disk. Returns those stations.

    Why this exists:
    ----------------
    A claim is a promise to download. If the download fails, that promise goes
    unmet -- and because the station is still claimed, no other box will try it,
    so it drops out of the run silently. Releasing gives a box that has not yet
    reached its own claim step a chance to pick it up.

    Only stations with no file are released. MassDownloader can write some files
    before raising, and releasing those would let another box fetch the same data
    a second time, which is the exact thing the claim exists to prevent.
    """
    unwritten = [
        s for s in mine
        if not _has_waveform_file(wav_dir, s["network"], s["station"])
    ]
    with claim_lock:
        claimed.difference_update(_station_key(s) for s in unwritten)
    return unwritten


def _make_mseed_storage(approved_stations: set[tuple[str, str]], wav_dir: Path):
    """
    Build a callable for MassDownloader's mseed_storage parameter.

    MassDownloader calls this once per channel/time-interval it considers
    downloading. Returning a file path means "download here"; returning True
    means "skip this interval" (ObsPy marks it IGNORE and fetches neither its
    waveform nor its StationXML). Anything else makes MassDownloader raise
    TypeError and abandon the whole request, so a station this box did not
    claim must get True, never None: ObsPy matches every requested network
    against every requested station, so a request can return stations that
    another box, or another part of this box, claimed.

    We use this to enforce the corridor distance filter: only stations
    that passed Phase 1 filtering are in approved_stations.
    """
    def storage(network, station, location, channel, starttime, endtime):
        if (network, station) not in approved_stations:
            return True
        loc = location if location else ""
        return str(wav_dir / f"{network}.{station}.{loc}.{channel}.mseed")

    return storage


def _process_one_box(
    req: dict,
    *,
    boxes_root: Path,
    track_points,
    clients: dict,
    box_providers: Sequence[str],
    auto_selection: bool,
    corridor_km: float,
    channel_priorities: Sequence[str],
    location_priorities: Sequence[str],
    overwrite_existing: bool,
    verbose: bool,
    claimed: set,
    claim_lock,
    threads_per_client: int,
    apply_processing: bool,
    processing_params: dict,
) -> dict:
    """
    Run the full download pipeline for a single box and return its result dict.

    Why this exists:
    ----------------
    Boxes are independent apart from the shared claim set, so pulling one box's
    work into its own function is what lets several of them run at once. It also
    keeps the per-box logic readable instead of nested three levels deep inside
    a loop.

    ``claimed`` and ``claim_lock`` are shared across every box in one run; each
    box also builds its own MassDownloader rather than sharing one, since
    MassDownloader carries per-instance state whose thread-safety is not
    documented and instantiating it is cheap.

    ``box_providers`` is this box's own ordered provider list, which is usually
    a small subset of the run's clients. Provider count is serial latency here:
    ObsPy runs availability queries one client after another, so querying every
    provider for every box would multiply out badly across a 30-box event.
    """
    box_id = req["box_id"]

    box_dir = boxes_root / box_id
    inv_dir = box_dir / "stations"
    wav_dir = box_dir / "waveforms"
    log_dir = box_dir / "logs"

    inv_dir.mkdir(parents=True, exist_ok=True)
    wav_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)

    existing_mseed = _count_files(wav_dir, "*.mseed")
    existing_xml = _count_files(inv_dir, "*.xml")

    if not overwrite_existing and existing_mseed > 0 and existing_xml > 0:
        # A skipped box still owns whatever is already on its disk. It has to
        # register that ownership, or a neighbour sharing those stations would
        # see them as unclaimed and fetch them again -- reintroducing on every
        # resumed run exactly the duplicates this claim mechanism removes.
        # The filenames carry the identity, so no network call is needed.
        existing_keys = _existing_station_keys(wav_dir)
        with claim_lock:
            claimed.update(existing_keys)

        if verbose:
            print(
                f"    skipping {box_id} (already has data; "
                f"retained {len(existing_keys)} existing claims)"
            )
        return {
            "box_id": box_id,
            "status": "skipped_existing",
            "existing_mseed_files": existing_mseed,
            "existing_stationxml_files": existing_xml,
            "claimed_station_count": len(existing_keys),
        }

    if verbose:
        print(f"    processing {box_id} ...")

    # ------------------------------------------------------------
    # Stage 1: gather candidate inventory files from providers
    # ------------------------------------------------------------
    provider_stationxml_files = []

    # Only this box's own providers, not every client in the run. A metadata-only
    # provider is queried here just like any other: "instruments exist near this
    # corridor" is a real result even when the waveforms cannot be fetched.
    box_clients = {name: clients[name] for name in box_providers if name in clients}

    if box_clients:
        with ThreadPoolExecutor(max_workers=max(1, len(box_clients))) as executor:
            futures = {
                executor.submit(_query_provider, name, client, req, channel_priorities, inv_dir): name
                for name, client in box_clients.items()
            }
            for future in as_completed(futures):
                provider_name = futures[future]
                try:
                    xml_path = future.result()
                    provider_stationxml_files.append(xml_path)
                    if verbose:
                        print(f"    inventory from {provider_name}: saved {xml_path.name}")
                except FDSNNoDataException:
                    if verbose:
                        print(f"    inventory from {provider_name}: no data")
                except Exception as e:
                    if verbose:
                        print(f"    inventory from {provider_name}: FAILED -> {repr(e)}")
    elif verbose:
        print(f"    {box_id}: no usable providers, skipping inventory query")

    # Parse raw candidate stations from the StationXML files we just saved.
    station_rows = parse_stationxml_files(provider_stationxml_files)

    # Reserved synthetic/test networks are dropped before anything else looks at
    # them, so they cannot be claimed, downloaded, or counted as coverage.
    station_rows, excluded_network_stations = _drop_excluded_networks(station_rows)
    if verbose and excluded_network_stations:
        print(
            f"    {box_id}: dropped {len(excluded_network_stations)} station(s) "
            f"in reserved networks {sorted(EXCLUDED_NETWORKS)}"
        )

    # Which providers reported each station, gathered before deduplication
    # collapses that away. Decides what can actually be claimed.
    reporters = _providers_by_station(station_rows)

    unique_stations = deduplicate_stations(station_rows)

    # ------------------------------------------------------------
    # Stage 2: keep only stations within the physical corridor
    # ------------------------------------------------------------
    kept_stations = filter_stations_by_track_distance(
        unique_stations,
        track_points=track_points,
        corridor_km=corridor_km,
    )

    # This file records *membership*: every station near this box, whether or
    # not this box is the one that ends up downloading it. Plotting and
    # reporting depend on that geometric fact, so it must not be narrowed to
    # the stations this box happens to own.
    filtered_summary_path = log_dir / "filtered_stations.json"
    with open(filtered_summary_path, "w", encoding="utf-8") as f:
        json.dump(kept_stations, f, indent=2, default=str)

    # ------------------------------------------------------------
    # Stage 2b: claim the stations no other box has taken
    # ------------------------------------------------------------
    # Only stations some provider here can actually serve are claimable. A
    # station known only to a metadata-only provider would otherwise be claimed
    # by a box that cannot fetch it, and the claim would stop every other box
    # from trying -- the exact silent loss the claim mechanism exists to
    # prevent, arriving through a provider capability gap instead of box overlap.
    obtainable, discovered_not_obtainable = _split_obtainable(kept_stations, reporters)

    mine = _claim_stations(obtainable, claimed, claim_lock)
    n_skipped_claimed_elsewhere = len(obtainable) - len(mine)

    if verbose:
        print(
            f"    {box_id}: {len(unique_stations)} candidates | "
            f"{len(kept_stations)} within {corridor_km} km | "
            f"{len(mine)} claimed here | "
            f"{n_skipped_claimed_elsewhere} already owned elsewhere"
        )
        if discovered_not_obtainable:
            print(
                f"    {box_id}: {len(discovered_not_obtainable)} station(s) found "
                f"but held only by providers without a waveform service"
            )

    # ------------------------------------------------------------
    # Stage 3: bulk waveform download via MassDownloader
    # ------------------------------------------------------------
    download_error = None
    groups = _station_groups(mine) if mine else []

    if groups:
        domain = RectangularDomain(
            minlatitude=req["lat_min"],
            maxlatitude=req["lat_max"],
            minlongitude=req["lon_min"],
            maxlongitude=req["lon_max"],
        )

        # Pass already-initialized Client objects rather than names: ObsPy's
        # _get_client uses an instance as-is, whereas a name makes it re-run
        # service discovery (0.16-0.33 s per provider) for every single box.
        # Metadata-only providers are left out because MassDownloader requires
        # both a station and a dataselect service and would discard them anyway.
        download_clients = [
            clients[name]
            for name in box_providers
            if name in clients and serves_waveforms(name)
        ]
        errors = []
        for group in groups:
            restrictions = Restrictions(
                starttime=UTCDateTime(req["t_start_utc"]),
                endtime=UTCDateTime(req["t_end_utc"]),
                network=",".join(sorted({s["network"] for s in group})),
                station=",".join(sorted({s["station"] for s in group})),
                channel_priorities=list(channel_priorities),
                location_priorities=list(location_priorities),
                reject_channels_with_gaps=True,
                minimum_length=0.9,
            )
            mdl = MassDownloader(providers=download_clients)

            try:
                mdl.download(
                    domain,
                    restrictions,
                    mseed_storage=_make_mseed_storage({_station_key(s) for s in group}, wav_dir),
                    stationxml_storage=str(inv_dir / "{network}.{station}.xml"),
                    threads_per_client=threads_per_client,
                )
            except Exception as e:
                errors.append(repr(e))
                if verbose:
                    print(f"    MassDownloader error: {errors[-1]}")
                # Anything this part claimed but never wrote goes back, so a box
                # that has not claimed yet can still reach it.
                released = _release_unwritten_claims(group, wav_dir, claimed, claim_lock)
                if verbose and released:
                    print(f"    released {len(released)} unwritten claims from {box_id}")
        if errors:
            download_error = errors[0] if len(errors) == 1 else "; ".join(errors)

    # Stations we took responsibility for but have no file for. Recorded rather
    # than inferred from a missing file, so a station lost this way is visible.
    claimed_not_downloaded = sorted(
        f"{s['network']}.{s['station']}"
        for s in mine
        if not _has_waveform_file(wav_dir, s["network"], s["station"])
    )

    new_mseed = _count_files(wav_dir, "*.mseed")
    new_xml = _count_files(inv_dir, "*.xml")

    box_result = {
        "box_id": box_id,
        "status": "ok",
        "candidate_station_count": len(unique_stations),
        # Membership: stations near this box, unchanged in meaning.
        "filtered_station_count": len(kept_stations),
        # Ownership: what this box actually took responsibility for.
        "claimed_station_count": len(mine),
        "skipped_claimed_elsewhere_count": n_skipped_claimed_elsewhere,
        "claimed_not_downloaded": claimed_not_downloaded,
        # Real stations in the corridor that no provider here can serve. A third
        # category, distinct from "claimed but the download failed": these were
        # never claimed, because claiming them would have been a promise nothing
        # could keep.
        "discovered_not_obtainable": discovered_not_obtainable,
        # Which providers this box actually asked, in the order it asked them,
        # and which known providers its geography ruled out. Without the second,
        # a box returning nothing is indistinguishable from a box where the one
        # relevant provider was never queried.
        #
        # This is what was *reached*, not what was selected: a provider whose
        # client failed to initialize is absent from box_clients and must not be
        # reported as queried, or the manifest would assert a query that never
        # happened. The failure itself is logged when it occurs.
        "providers_queried": list(box_clients),
        "providers_skipped_by_region": skipped_by_region(
            req, box_providers, auto=auto_selection
        ),
        # How many download requests the box was sent in (1 unless its claimed
        # list would make a URL longer than MAX_REQUEST_URL_BYTES; 0 if it
        # claimed none).
        "request_parts": len(groups),
        "mseed_files": new_mseed,
        "stationxml_files": new_xml,
    }
    if excluded_network_stations:
        box_result["excluded_network_stations"] = excluded_network_stations

    if download_error is not None:
        box_result["download_error"] = download_error

    # ------------------------------------------------------------
    # Optional: process this box's waveforms right after download
    # ------------------------------------------------------------
    if apply_processing and new_mseed > 0:
        if verbose:
            print(f"    processing {box_id} ...")
        proc_result = process_box(
            box_dir,
            overwrite_existing=overwrite_existing,
            verbose=verbose,
            **processing_params,
        )
        box_result["processing"] = {
            "traces_in": proc_result["traces_in"],
            "traces_out": proc_result["traces_out"],
            "skipped_existing": proc_result["skipped_existing"],
            "n_errors": len(proc_result["errors"]),
        }

    return box_result


def download_boxes(
    download_requests: Iterable[dict],
    track_points,
    output_base: str | Path,
    event_name: str,
    corridor_km: float = 100.0,
    # "auto" selects providers per box from where they actually hold stations.
    # An explicit sequence replaces that entirely and is used in the order
    # given. None means "auto" as well: it used to yield an empty list, so a run
    # silently downloaded nothing.
    providers: Sequence[str] | str | None = AUTO,
    # Always queried, never region-filtered, ranked last. This is how an amateur
    # network is layered on top of automatic selection without replacing it.
    extra_providers: Sequence[str] = (),
    channel_priorities: Sequence[str] = ("HHZ", "BHZ"),
    location_priorities: Sequence[str] = DEFAULT_LOCATION_PRIORITIES,
    overwrite_existing: bool = False,
    verbose: bool = True,

    # ------------------------------------------------------------------
    # Concurrency
    # ------------------------------------------------------------------
    # max_workers is how many boxes are downloaded at once; threads_per_client
    # is how many download threads MassDownloader uses per provider within a
    # box. Together they decide how work is spread. They do not decide the
    # load on a provider: however they are set, the run keeps at most
    # PROVIDER_CONCURRENCY_LIMIT (3) requests in flight against any one
    # provider, and requests beyond that wait their turn. max_workers=1 runs
    # fully sequentially and gives deterministic box ownership.
    max_workers: int = 3,
    threads_per_client: int = 3,

    # ------------------------------------------------------------------
    # Optional post-download processing
    # ------------------------------------------------------------------
    # When apply_processing is False (default), raw data is downloaded and
    # nothing else happens -- this preserves the original behavior. When it
    # is True, each box is processed immediately after its waveforms land
    # on disk, using the parameters below. All defaults match process_boxes()
    # so the one-shot and two-step workflows produce identical output.
    apply_processing: bool = False,
    # Pre-processing (before response removal)
    demean: bool = True,
    detrend_linear: bool = True,
    taper_pct: float = DEFAULT_TAPER_PCT,
    # Response removal
    output: str = DEFAULT_OUTPUT,
    pre_filt_low: tuple[float, float] | None = DEFAULT_PRE_FILT_LOW,
    water_level: float = DEFAULT_WATER_LEVEL,
    # Bandpass (after response removal)
    apply_bandpass: bool = True,
    freqmin: float = DEFAULT_FREQMIN,
    freqmax: float = DEFAULT_FREQMAX,
    corners: int = DEFAULT_CORNERS,
    zerophase: bool = DEFAULT_ZEROPHASE
) -> dict:
    """
    Main box-based download pipeline.

    High-level logic:
    -----------------
    For each box:
        1. Query candidate station inventory inside the box
        2. Parse and deduplicate stations
        3. Filter stations by distance to the propagated track
        4. Claim the stations no other box has already taken
        5. Download waveforms only for the stations this box claimed
        6. Save a manifest describing what happened

    Ownership across boxes:
    -----------------------
    Neighbouring boxes overlap, so one physical station is often near several
    of them. Each station is downloaded once, under whichever box claims it
    first, using that box's own time window -- adjacent windows overlap almost
    entirely, so a per-station merged window would buy tens of seconds against
    a window of many minutes and is not worth the complexity.

    Every box still records *all* the stations near it in its
    ``logs/filtered_stations.json`` and in ``filtered_station_count``, whether
    or not it was the box that downloaded them. Ownership is reported
    separately as ``claimed_station_count`` and
    ``skipped_claimed_elsewhere_count``.

    Concurrency:
    ------------
    ``max_workers`` boxes are downloaded at a time (default 3), each using up
    to ``threads_per_client`` download threads per provider (default 3).
    Overlapping boxes often share a provider, so these would otherwise multiply
    into the load on it. Instead, every request the run sends to a provider
    (inventory, availability, waveforms, StationXML) takes one of
    ``PROVIDER_CONCURRENCY_LIMIT`` permits (3, SCEDC's published limit), so no
    provider ever has more than 3 of this run's requests in flight. A request
    over the limit waits; nothing fails because of it. The limit is per run:
    two runs executing at once in one process each get their own 3.

    Which box ends up owning a station
    near several boxes is not deterministic when ``max_workers > 1``; the set of
    downloaded stations is. Pass ``max_workers=1`` for fully deterministic,
    sequential behaviour.
    """
    requests = list(download_requests)

    run_folder = Path(output_base) / event_name
    boxes_root = run_folder / "boxes"
    boxes_root.mkdir(parents=True, exist_ok=True)

    # Resolve each box's own provider list up front. Doing it here rather than
    # inside the workers means clients can be built once for the whole run: a
    # box's list is usually a small subset, but the union across boxes is what
    # actually needs initializing.
    selection_mode = "explicit" if (providers is not None and providers != AUTO) else AUTO
    providers_by_box = {
        req["box_id"]: resolve_providers(req, providers, extra_providers)
        for req in requests
    }

    provider_names = _normalize_providers(
        dict.fromkeys(p for names in providers_by_box.values() for p in names)
    )

    # Initialize provider clients once up front. Each is gated so the run as a
    # whole never has more than PROVIDER_CONCURRENCY_LIMIT requests in flight
    # against that provider, however many boxes and threads share it. The
    # permits belong to this run, like the clients themselves.
    #
    # Permits are keyed by server, not provider name. Aliases already collapse
    # to one name, but IRISPH5 is a distinct provider on EarthScope's server:
    # named alongside EARTHSCOPE it must share EarthScope's permits, not double
    # them. Clients without a base_url (test fakes) fall back to their name.
    clients = {}
    permits_by_server: dict[str, threading.BoundedSemaphore] = {}
    # Service discovery is a few requests per provider; building the clients
    # side by side instead of one after another saves seconds per run.
    def _build(name):
        try:
            return name, _new_client(name), None
        except Exception as e:
            return name, None, e

    with ThreadPoolExecutor(max_workers=max(1, len(provider_names))) as pool:
        built = list(pool.map(_build, provider_names))

    for provider_name, client, error in built:
        try:
            if error is not None:
                raise error
            server = getattr(client, "base_url", None) or provider_name
            permits = permits_by_server.setdefault(
                server, threading.BoundedSemaphore(PROVIDER_CONCURRENCY_LIMIT)
            )
            clients[provider_name] = _limit_concurrency(client, permits)
        except Exception as e:
            if verbose:
                print(f"Could not initialize provider {provider_name}: {repr(e)}")

    if verbose:
        per_box = [len(v) for v in providers_by_box.values()] or [0]
        print(
            f"Providers ({selection_mode}): {len(clients)} initialized, "
            f"{sum(per_box) / len(per_box):.1f} per box on average"
        )

    # Shared across every box in this run: the set of stations already spoken
    # for, and the lock guarding it. Local to this call, never module state --
    # two concurrent download_boxes() runs for different events must not see
    # each other's claims.
    claimed: set[tuple[str, str]] = set()
    claim_lock = threading.Lock()

    # Register everything already on disk before any box runs.
    #
    # Doing this only inside the workers is not enough. A box that will be
    # skipped registers its stations when its turn comes, but a *fresh* box
    # that runs earlier -- because it was submitted first, or simply won the
    # race for a worker slot -- would see those stations as unclaimed and
    # download a second copy. That is the same duplication this whole
    # mechanism exists to prevent, just triggered by resume ordering rather
    # than by box overlap.
    #
    # Only boxes that will actually be skipped are pre-registered, matching
    # the skip condition below exactly: a partially-downloaded box still needs
    # to run and re-request whatever it is missing.
    if not overwrite_existing:
        for req in requests:
            box_dir = boxes_root / req["box_id"]
            wav_dir, inv_dir = box_dir / "waveforms", box_dir / "stations"
            if not wav_dir.is_dir() or not inv_dir.is_dir():
                continue
            if _count_files(wav_dir, "*.mseed") > 0 and _count_files(inv_dir, "*.xml") > 0:
                claimed.update(_existing_station_keys(wav_dir))

        if verbose and claimed:
            print(f"Pre-registered {len(claimed)} stations already on disk")

    processing_params = {
        "demean": demean,
        "detrend_linear": detrend_linear,
        "taper_pct": taper_pct,
        "output": output,
        "pre_filt_low": pre_filt_low,
        "water_level": water_level,
        "apply_bandpass": apply_bandpass,
        "freqmin": freqmin,
        "freqmax": freqmax,
        "corners": corners,
        "zerophase": zerophase,
    }

    def _run(req):
        return _process_one_box(
            req,
            boxes_root=boxes_root,
            track_points=track_points,
            clients=clients,
            box_providers=providers_by_box[req["box_id"]],
            auto_selection=(selection_mode == AUTO),
            corridor_km=corridor_km,
            channel_priorities=channel_priorities,
            location_priorities=location_priorities,
            overwrite_existing=overwrite_existing,
            verbose=verbose,
            claimed=claimed,
            claim_lock=claim_lock,
            threads_per_client=threads_per_client,
            apply_processing=apply_processing,
            processing_params=processing_params,
        )

    # Boxes are submitted in order so that, with spare worker capacity, claims
    # tend to fall in box order. Ownership is still a race under load -- the
    # guarantee is the downloaded station *set*, not which box holds a given
    # station. max_workers=1 makes ownership deterministic.
    n_workers = max(1, int(max_workers))
    if n_workers > MAX_WORKERS_CAP:
        warnings.warn(
            f"max_workers={n_workers} exceeds the safety cap of "
            f"{MAX_WORKERS_CAP}; clamping. The cap bounds how many boxes run "
            f"at once. Load on each provider is bounded separately, at "
            f"{PROVIDER_CONCURRENCY_LIMIT} requests in flight per provider, so "
            f"more workers mostly wait on the same providers. Raise "
            f"groundtrack.download.MAX_WORKERS_CAP deliberately if you need to.",
            stacklevel=2,
        )
        n_workers = MAX_WORKERS_CAP
    results_by_box: dict[str, dict] = {}

    def _failure_result(box_id: str, e: Exception) -> dict:
        # One box blowing up must not take the run with it. Applied identically
        # whether boxes run sequentially or concurrently, so max_workers does
        # not change how a failure is handled.
        if verbose:
            print(f"    {box_id}: FAILED -> {repr(e)}")
        return {"box_id": box_id, "status": "failed", "error": repr(e)}

    if n_workers == 1:
        for req in requests:
            try:
                results_by_box[req["box_id"]] = _run(req)
            except Exception as e:
                results_by_box[req["box_id"]] = _failure_result(req["box_id"], e)
    else:
        with ThreadPoolExecutor(max_workers=n_workers) as executor:
            futures = {executor.submit(_run, req): req["box_id"] for req in requests}
            for future in as_completed(futures):
                box_id = futures[future]
                try:
                    results_by_box[box_id] = future.result()
                except Exception as e:
                    results_by_box[box_id] = _failure_result(box_id, e)

    # Report in request order regardless of completion order.
    results = [results_by_box[req["box_id"]] for req in requests]

    n_ok = sum(1 for r in results if r["status"] == "ok")
    n_skip = sum(1 for r in results if r["status"] == "skipped_existing")
    n_fail = sum(1 for r in results if r["status"] == "failed")

    manifest = {
        "event_name": event_name,
        "run_folder": str(run_folder),
        "boxes_root": str(boxes_root),
        "total_requests": len(requests),
        # Retained with its original type and rough meaning ("what this run
        # talked to") for anything already parsing manifests. Selection is now
        # per box, so this is the union across boxes; the per-box detail is in
        # each result's providers_queried.
        "providers": [p for p in provider_names if isinstance(p, str)],
        "provider_selection_mode": selection_mode,
        "extra_providers": [str(p) for p in extra_providers],
        # Which build of the region map produced this run's selection, so a past
        # run's provider choice can be reconstructed later.
        "provider_regions_generated_utc": REGIONS_GENERATED_UTC,
        "channel_priorities": list(channel_priorities),
        "location_priorities": list(location_priorities),
        "corridor_km": corridor_km,
        "max_workers": n_workers,
        "threads_per_client": threads_per_client,
        "provider_concurrency_limit": PROVIDER_CONCURRENCY_LIMIT,
        "max_request_url_bytes": MAX_REQUEST_URL_BYTES,
        # Distinct stations this run took ownership of. Not every claim yields a
        # file -- a provider can decline an individual station without raising --
        # so per-box "claimed_not_downloaded" records the shortfall.
        "unique_stations_claimed": len(claimed),
        "ok": n_ok,
        "skipped_existing": n_skip,
        "failed": n_fail,
        "processing": {
            "applied": apply_processing,
            "params": {
                "demean": demean,
                "detrend_linear": detrend_linear,
                "taper_pct": taper_pct,
                "output": output,
                "pre_filt_low": list(pre_filt_low) if pre_filt_low is not None else None,
                "water_level": water_level,
                "apply_bandpass": apply_bandpass,
                "freqmin": freqmin,
                "freqmax": freqmax,
                "corners": corners,
                "zerophase": zerophase,
            } if apply_processing else None,
        },
        "results": results,
    }

    manifest_path = run_folder / "download_manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, default=str)

    if verbose:
        print("\n=== Download Summary ===")
        print("OK:", n_ok, "| Skipped:", n_skip, "| Failed:", n_fail)
        print("Manifest saved to:", manifest_path)

    return manifest