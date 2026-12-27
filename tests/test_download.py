"""
Unit tests for groundtrack.download.

The pure helpers are tested directly. download_boxes is driven with faked FDSN
Client and MassDownloader (monkeypatched at their module-level names) so the
real filtering, storage-callback, file-counting, and manifest logic run with no
network. All on tmp_path.
"""

import json
from datetime import datetime, timezone

import pytest

from groundtrack.download import (
    _normalize_providers,
    _count_files,
    _make_mseed_storage,
    _query_provider,
    DEFAULT_LOCATION_PRIORITIES,
    download_boxes,
)

from conftest import FakeFDSNClient, FakeMassDownloader


# --------------------------------------------------------------------------- #
# pure helpers
# --------------------------------------------------------------------------- #

def test_normalize_providers():
    assert _normalize_providers(None) == []
    assert _normalize_providers(("A", "B")) == ["A", "B"]
    assert _normalize_providers(["A", "B"]) == ["A", "B"]
    assert all(isinstance(p, str) for p in _normalize_providers([1, 2]))


def test_count_files_recursive(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "x.mseed").write_text("")
    (tmp_path / "a" / "b" / "y.mseed").write_text("")
    (tmp_path / "a" / "z.xml").write_text("")
    assert _count_files(tmp_path, "*.mseed") == 2
    assert _count_files(tmp_path, "*.xml") == 1


def test_make_mseed_storage_gates_on_approved(tmp_path):
    storage = _make_mseed_storage({("ZZ", "AAA")}, tmp_path)
    approved_path = storage("ZZ", "AAA", "", "HHZ", None, None)
    assert approved_path == str(tmp_path / "ZZ.AAA..HHZ.mseed")
    assert storage("ZZ", "BBB", "", "HHZ", None, None) is True   # ObsPy: True = skip


def _request(box_id="box_000"):
    return {
        "box_id": box_id,
        "lat_min": -1.0,
        "lat_max": 6.0,
        "lon_min": 0.0,
        "lon_max": 10.0,
        "t_start_utc": datetime(2020, 1, 1, 0, 0, 0, tzinfo=timezone.utc),
        "t_end_utc": datetime(2020, 1, 1, 0, 10, 0, tzinfo=timezone.utc),
    }


# --------------------------------------------------------------------------- #
# _query_provider
# --------------------------------------------------------------------------- #

def test_query_provider_writes_stationxml_and_returns_path(tmp_path):
    client = FakeFDSNClient([("ZZ", "STA", 0.0, 0.0)])
    xml_path = _query_provider("MYPROVIDER", client, _request(), ["HHZ", "BHZ"], tmp_path)
    assert xml_path == tmp_path / "MYPROVIDER_stations.xml"
    assert xml_path.exists()


def test_query_provider_raises_on_no_data(tmp_path):
    from obspy.clients.fdsn.header import FDSNNoDataException

    class NoDataClient:
        def get_stations(self, **kwargs):
            raise FDSNNoDataException("no data")

    with pytest.raises(FDSNNoDataException):
        _query_provider("MYPROVIDER", NoDataClient(), _request(), ["HHZ"], tmp_path)


def test_query_provider_raises_on_generic_error(tmp_path):
    class FailingClient:
        def get_stations(self, **kwargs):
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        _query_provider("MYPROVIDER", FailingClient(), _request(), ["HHZ"], tmp_path)


# --------------------------------------------------------------------------- #
# download_boxes with faked clients
# --------------------------------------------------------------------------- #

def _patch_clients(monkeypatch, stations, mdl=FakeMassDownloader):
    monkeypatch.setattr(
        "groundtrack.download.Client", lambda name, **kw: FakeFDSNClient(stations)
    )
    monkeypatch.setattr("groundtrack.download.MassDownloader", mdl)


# Two candidate stations: NEAR (~55 km off the equator track) and FAR (~555 km).
STATIONS = [("ZZ", "NEAR", 0.5, 5.0), ("ZZ", "FAR", 5.0, 5.0)]


def test_download_boxes_happy_path(tmp_path, monkeypatch, make_track):
    _patch_clients(monkeypatch, STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        [_request()], track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False,
    )

    assert manifest["ok"] == 1
    assert manifest["skipped_existing"] == 0
    assert manifest["failed"] == 0
    assert manifest["processing"]["applied"] is False

    box = manifest["results"][0]
    assert box["status"] == "ok"
    assert box["candidate_station_count"] == 2
    assert box["filtered_station_count"] == 1   # only NEAR
    assert box["mseed_files"] == 1
    assert box["stationxml_files"] >= 1

    assert (tmp_path / "ev" / "download_manifest.json").exists()


def test_download_boxes_skips_existing(tmp_path, monkeypatch, make_track):
    _patch_clients(monkeypatch, STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    # Pre-seed the box under the exact layout download_boxes inspects.
    box_dir = tmp_path / "ev" / "boxes" / "box_000"
    (box_dir / "waveforms").mkdir(parents=True)
    (box_dir / "stations").mkdir(parents=True)
    (box_dir / "waveforms" / "old.mseed").write_text("x")
    (box_dir / "stations" / "old.xml").write_text("x")

    manifest = download_boxes(
        [_request()], track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), overwrite_existing=False, verbose=False,
    )

    assert manifest["skipped_existing"] == 1
    assert manifest["results"][0]["status"] == "skipped_existing"


def test_download_boxes_apply_processing(tmp_path, monkeypatch, make_track):
    _patch_clients(monkeypatch, STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        [_request()], track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), apply_processing=True, verbose=False,
    )

    box = manifest["results"][0]
    assert "processing" in box
    assert set(box["processing"]) == {"traces_in", "traces_out", "skipped_existing", "n_errors"}
    assert manifest["processing"]["applied"] is True


def test_download_boxes_all_stations_rejected(tmp_path, monkeypatch, make_track):
    # Only the FAR station exists -> nothing passes the corridor filter.
    _patch_clients(monkeypatch, [("ZZ", "FAR", 5.0, 5.0)])
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        [_request()], track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False,
    )

    box = manifest["results"][0]
    assert box["status"] == "ok"
    assert box["filtered_station_count"] == 0
    assert box["mseed_files"] == 0


def test_download_boxes_tolerates_client_init_failure(tmp_path, monkeypatch, make_track):
    def _raising_client(name, **kw):
        raise RuntimeError("provider down")

    monkeypatch.setattr("groundtrack.download.Client", _raising_client)
    monkeypatch.setattr("groundtrack.download.MassDownloader", FakeMassDownloader)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        [_request()], track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), verbose=False,
    )
    # No provider clients -> no candidates, but the run completes cleanly.
    assert manifest["ok"] == 1
    assert manifest["failed"] == 0
    assert manifest["results"][0]["candidate_station_count"] == 0


@pytest.mark.parametrize("exc", ["nodata", "generic"])
def test_download_boxes_tolerates_get_stations_errors(tmp_path, monkeypatch, make_track, exc):
    from obspy.clients.fdsn.header import FDSNNoDataException

    error = FDSNNoDataException("no data") if exc == "nodata" else RuntimeError("boom")

    class RaisingClient:
        def get_stations(self, **kwargs):
            raise error

    monkeypatch.setattr("groundtrack.download.Client", lambda name, **kw: RaisingClient())
    monkeypatch.setattr("groundtrack.download.MassDownloader", FakeMassDownloader)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        [_request()], track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), verbose=False,
    )
    box = manifest["results"][0]
    assert box["status"] == "ok"
    assert box["candidate_station_count"] == 0  # query failed -> no candidates
    assert manifest["failed"] == 0


def test_download_boxes_tolerates_massdownloader_error(tmp_path, monkeypatch, make_track):
    class RaisingMDL(FakeMassDownloader):
        def download(self, *args, **kwargs):
            raise RuntimeError("download blew up")

    _patch_clients(monkeypatch, STATIONS, mdl=RaisingMDL)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        [_request()], track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False,
    )
    box = manifest["results"][0]
    assert box["status"] == "ok"
    assert box["mseed_files"] == 0  # downloader raised, nothing written
    assert manifest["failed"] == 0


# --------------------------------------------------------------------------- #
# cross-box ownership: each physical station downloaded at most once
# --------------------------------------------------------------------------- #

def _overlapping_requests(n_boxes=3):
    """
    Requests whose boxes all span the same ground, so every candidate station
    is near every box. This is the pathological version of the real overlap:
    without a claim, each box downloads all of them.
    """
    return [_request(box_id=f"box_{i:03d}") for i in range(n_boxes)]


# Three stations, all within the corridor of the equator track.
SHARED_STATIONS = [
    ("ZZ", "AAA", 0.2, 2.0),
    ("ZZ", "BBB", 0.3, 5.0),
    ("ZZ", "CCC", 0.4, 8.0),
]


def _downloaded_station_set(boxes_root):
    """Every (box_id, station) actually written to disk under boxes_root."""
    return {
        (p.parts[-3], p.name.split(".")[1])
        for p in boxes_root.rglob("waveforms/*.mseed")
    }


def test_station_in_multiple_boxes_is_downloaded_exactly_once(
    tmp_path, monkeypatch, make_track
):
    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        _overlapping_requests(3), track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False, max_workers=1,
    )

    boxes_root = tmp_path / "ev" / "boxes"
    downloaded = _downloaded_station_set(boxes_root)

    # Three stations, three fully overlapping boxes -> still three files.
    assert len(downloaded) == 3
    assert {sta for _, sta in downloaded} == {"AAA", "BBB", "CCC"}
    assert manifest["unique_stations_claimed"] == 3

    # Every box still reports all three as *near* it, even though one box owns them.
    for box in manifest["results"]:
        assert box["filtered_station_count"] == 3


def test_first_box_claims_and_later_boxes_skip(tmp_path, monkeypatch, make_track):
    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        _overlapping_requests(3), track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False, max_workers=1,
    )

    first, second, third = manifest["results"]

    # Sequential ownership is deterministic: the first box takes everything.
    assert first["claimed_station_count"] == 3
    assert first["skipped_claimed_elsewhere_count"] == 0
    assert first["mseed_files"] == 3

    for later in (second, third):
        assert later["claimed_station_count"] == 0
        assert later["skipped_claimed_elsewhere_count"] == 3
        assert later["mseed_files"] == 0
        # Downloading nothing because a neighbour owns it is a normal outcome.
        assert later["status"] == "ok"


def test_membership_recorded_for_boxes_that_downloaded_nothing(
    tmp_path, monkeypatch, make_track
):
    """filtered_stations.json is geometry, not bookkeeping: a box that owns no
    station still lists the stations near it, because plotting depends on it."""
    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    download_boxes(
        _overlapping_requests(2), track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False, max_workers=1,
    )

    second = tmp_path / "ev" / "boxes" / "box_001"
    assert not list((second / "waveforms").glob("*.mseed"))

    listed = json.loads((second / "logs" / "filtered_stations.json").read_text())
    assert {s["station"] for s in listed} == {"AAA", "BBB", "CCC"}


def test_claim_released_when_download_fails_and_reclaimed_by_later_box(
    tmp_path, monkeypatch, make_track
):
    """A claim is a promise to download. If the download fails outright, the
    promise must be handed back, or the station silently vanishes from the run."""
    calls = {"n": 0}

    class FailFirstBoxMDL(FakeMassDownloader):
        def download(self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("first box download blew up")
            return super().download(*args, **kwargs)

    _patch_clients(monkeypatch, SHARED_STATIONS, mdl=FailFirstBoxMDL)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        _overlapping_requests(2), track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False, max_workers=1,
    )

    first, second = manifest["results"]

    # First box claimed all three, wrote none, and recorded the shortfall.
    assert first["claimed_station_count"] == 3
    assert first["mseed_files"] == 0
    assert sorted(first["claimed_not_downloaded"]) == ["ZZ.AAA", "ZZ.BBB", "ZZ.CCC"]
    assert "download_error" in first

    # Released, so the second box picks them up rather than skipping them.
    assert second["claimed_station_count"] == 3
    assert second["mseed_files"] == 3


def test_partial_write_keeps_claims_for_stations_already_on_disk(
    tmp_path, monkeypatch, make_track
):
    """Releasing everything on failure would let a neighbour re-fetch the files
    that did land -- the exact duplicate the claim exists to prevent."""
    class PartialThenRaiseMDL(FakeMassDownloader):
        raised = False

        def download(self, domain, restrictions, mseed_storage=None,
                     stationxml_storage=None, threads_per_client=3):
            if not PartialThenRaiseMDL.raised:
                PartialThenRaiseMDL.raised = True
                # Write exactly one station, then fail.
                path = mseed_storage("ZZ", "AAA", "", "HHZ",
                                     restrictions.starttime, restrictions.endtime)
                if path:
                    from conftest import _write_min_mseed
                    _write_min_mseed(path, "ZZ", "AAA", "HHZ")
                raise RuntimeError("died after one write")
            return super().download(domain, restrictions, mseed_storage,
                                    stationxml_storage, threads_per_client)

    _patch_clients(monkeypatch, SHARED_STATIONS, mdl=PartialThenRaiseMDL)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        _overlapping_requests(2), track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False, max_workers=1,
    )

    first, second = manifest["results"]

    # AAA landed, so its claim is kept; only BBB and CCC go back.
    assert first["claimed_not_downloaded"] == ["ZZ.BBB", "ZZ.CCC"]
    assert second["claimed_station_count"] == 2

    # AAA is on disk exactly once across the whole run.
    downloaded = _downloaded_station_set(tmp_path / "ev" / "boxes")
    assert sum(1 for _, sta in downloaded if sta == "AAA") == 1


def test_one_box_failing_does_not_abort_the_run(tmp_path, monkeypatch, make_track):
    class RaiseOnSecondBox(FakeMassDownloader):
        def download(self, domain, restrictions, *args, **kwargs):
            if "BBB" in (restrictions.station or ""):
                raise RuntimeError("box blew up")
            return super().download(domain, restrictions, *args, **kwargs)

    _patch_clients(monkeypatch, SHARED_STATIONS, mdl=RaiseOnSecondBox)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        _overlapping_requests(3), track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False, max_workers=1,
    )

    assert len(manifest["results"]) == 3
    assert all("box_id" in r for r in manifest["results"])


@pytest.mark.parametrize("max_workers", [1, 2, 4])
def test_downloaded_station_set_is_identical_at_any_concurrency(
    tmp_path, monkeypatch, make_track, max_workers
):
    """The guarantee is the run-wide station set, not which box holds what."""
    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    download_boxes(
        _overlapping_requests(4), track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False,
        max_workers=max_workers,
    )

    downloaded = _downloaded_station_set(tmp_path / "ev" / "boxes")
    assert {sta for _, sta in downloaded} == {"AAA", "BBB", "CCC"}
    # At most once, whichever box won the race.
    assert len(downloaded) == 3


def test_results_reported_in_request_order_regardless_of_completion(
    tmp_path, monkeypatch, make_track
):
    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    requests = _overlapping_requests(5)
    manifest = download_boxes(
        requests, track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False, max_workers=4,
    )

    assert [r["box_id"] for r in manifest["results"]] == [
        r["box_id"] for r in requests
    ]


def test_manifest_records_concurrency_settings(tmp_path, monkeypatch, make_track):
    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        [_request()], track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False,
        max_workers=2, threads_per_client=5,
    )

    assert manifest["max_workers"] == 2
    assert manifest["threads_per_client"] == 5


# --------------------------------------------------------------------------- #
# claim primitives under contention
# --------------------------------------------------------------------------- #

def test_concurrent_claims_never_hand_the_same_station_to_two_callers():
    """Many threads racing on one claim set: every station goes to exactly one."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from groundtrack.download import _claim_stations

    candidates = [
        {"network": "ZZ", "station": f"S{i:03d}"} for i in range(200)
    ]
    claimed: set = set()
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()  # maximise the overlap between claim attempts
        return _claim_stations(candidates, claimed, lock)

    with ThreadPoolExecutor(max_workers=8) as ex:
        batches = [f.result() for f in [ex.submit(worker) for _ in range(8)]]

    handed_out = [s["station"] for batch in batches for s in batch]

    # Every station claimed exactly once across all threads, none lost.
    assert len(handed_out) == len(set(handed_out)) == 200
    assert len(claimed) == 200


def test_release_only_returns_stations_without_files(tmp_path):
    import threading

    from groundtrack.download import _claim_stations, _release_unwritten_claims

    stations = [
        {"network": "ZZ", "station": "WROTE"},
        {"network": "ZZ", "station": "MISSING"},
    ]
    claimed: set = set()
    lock = threading.Lock()

    mine = _claim_stations(stations, claimed, lock)
    assert len(claimed) == 2

    (tmp_path / "ZZ.WROTE..HHZ.mseed").write_text("")

    released = _release_unwritten_claims(mine, tmp_path, claimed, lock)

    assert [s["station"] for s in released] == ["MISSING"]
    assert claimed == {("ZZ", "WROTE")}


@pytest.mark.parametrize("max_workers", [1, 3])
def test_unexpected_box_error_is_isolated_at_any_concurrency(
    tmp_path, monkeypatch, make_track, max_workers
):
    """An error escaping the per-box worker must be contained identically
    whether boxes run sequentially or concurrently."""
    import groundtrack.download as dl

    real = dl._process_one_box

    def boom_on_second(req, **kwargs):
        if req["box_id"] == "box_001":
            raise RuntimeError("unexpected worker failure")
        return real(req, **kwargs)

    _patch_clients(monkeypatch, SHARED_STATIONS)
    monkeypatch.setattr(dl, "_process_one_box", boom_on_second)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        _overlapping_requests(3), track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False,
        max_workers=max_workers,
    )

    by_id = {r["box_id"]: r for r in manifest["results"]}
    assert by_id["box_001"]["status"] == "failed"
    assert "unexpected worker failure" in by_id["box_001"]["error"]
    assert manifest["failed"] == 1

    # The other boxes still ran and still produced data.
    assert by_id["box_000"]["status"] == "ok"
    assert by_id["box_002"]["status"] == "ok"
    assert manifest["ok"] == 2


# --------------------------------------------------------------------------- #
# resumed runs: skipped boxes still own what is already on their disk
# --------------------------------------------------------------------------- #

def test_resume_does_not_redownload_stations_owned_by_a_skipped_box(
    tmp_path, monkeypatch, make_track
):
    """A skipped box never runs discovery, so it must register the stations it
    already holds -- otherwise a neighbour sees them as unclaimed and fetches
    them again, reintroducing duplicates on every resumed run."""
    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)
    requests = _overlapping_requests(2)

    common = dict(
        output_base=tmp_path, event_name="ev", providers=("TEST",),
        corridor_km=100.0, verbose=False, max_workers=1,
    )

    download_boxes(requests, track, **common)
    # Second pass over the same output: box_000 now has data and is skipped.
    manifest = download_boxes(requests, track, **common)

    assert manifest["results"][0]["status"] == "skipped_existing"

    downloaded = _downloaded_station_set(tmp_path / "ev" / "boxes")
    counts = {}
    for _, sta in downloaded:
        counts[sta] = counts.get(sta, 0) + 1

    assert counts == {"AAA": 1, "BBB": 1, "CCC": 1}


def test_skipped_box_reports_the_claims_it_retained(tmp_path, monkeypatch, make_track):
    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)
    requests = _overlapping_requests(2)
    common = dict(
        output_base=tmp_path, event_name="ev", providers=("TEST",),
        corridor_km=100.0, verbose=False, max_workers=1,
    )

    download_boxes(requests, track, **common)
    manifest = download_boxes(requests, track, **common)

    skipped = manifest["results"][0]
    assert skipped["status"] == "skipped_existing"
    assert skipped["claimed_station_count"] == 3
    # The neighbour finds nothing left to take.
    assert manifest["results"][1]["claimed_station_count"] == 0
    assert manifest["unique_stations_claimed"] == 3


def test_existing_station_keys_reads_identities_from_filenames(tmp_path):
    from groundtrack.download import _existing_station_keys

    (tmp_path / "ZZ.AAA..HHZ.mseed").write_text("")
    (tmp_path / "YY.BBB.00.BHZ.mseed").write_text("")
    (tmp_path / "notes.txt").write_text("")          # ignored, not mseed
    (tmp_path / "malformed.mseed").write_text("")    # ignored, unparseable

    assert _existing_station_keys(tmp_path) == {("ZZ", "AAA"), ("YY", "BBB")}


def test_max_workers_is_capped_with_a_warning(tmp_path, monkeypatch, make_track):
    """An accidental huge max_workers must not be honoured: it would spawn that
    many box threads, nearly all of them waiting on the same providers."""
    from groundtrack.download import MAX_WORKERS_CAP

    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    with pytest.warns(UserWarning, match="exceeds the safety cap"):
        manifest = download_boxes(
            _overlapping_requests(2), track, output_base=tmp_path, event_name="ev",
            providers=("TEST",), corridor_km=100.0, verbose=False,
            max_workers=500,
        )

    assert manifest["max_workers"] == MAX_WORKERS_CAP
    # Still correct, just bounded.
    downloaded = _downloaded_station_set(tmp_path / "ev" / "boxes")
    assert len(downloaded) == 3


def test_max_workers_at_the_cap_does_not_warn(tmp_path, monkeypatch, make_track):
    import warnings as _w
    from groundtrack.download import MAX_WORKERS_CAP

    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    with _w.catch_warnings():
        _w.simplefilter("error")  # any warning becomes a failure
        manifest = download_boxes(
            _overlapping_requests(2), track, output_base=tmp_path, event_name="ev",
            providers=("TEST",), corridor_km=100.0, verbose=False,
            max_workers=MAX_WORKERS_CAP,
        )
    assert manifest["max_workers"] == MAX_WORKERS_CAP


@pytest.mark.parametrize("seeded_first", [True, False])
@pytest.mark.parametrize("max_workers", [1, 3])
def test_resume_is_order_independent(
    tmp_path, monkeypatch, make_track, seeded_first, max_workers
):
    """Existing on-disk stations must be registered before ANY box runs.

    Registering them only when the skipped box's own turn arrives is not
    enough: a fresh box processed earlier -- by submission order, or by
    winning a worker slot -- would claim those stations and download a
    second copy.
    """
    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    seeded_id, fresh_id = ("box_000", "box_001") if seeded_first else ("box_001", "box_000")

    seeded = tmp_path / "ev" / "boxes" / seeded_id
    (seeded / "waveforms").mkdir(parents=True)
    (seeded / "stations").mkdir(parents=True)
    for net, sta, *_ in SHARED_STATIONS:
        (seeded / "waveforms" / f"{net}.{sta}..HHZ.mseed").write_text("x")
    (seeded / "stations" / "ZZ.AAA.xml").write_text("x")

    manifest = download_boxes(
        [_request("box_000"), _request("box_001")], track,
        output_base=tmp_path, event_name="ev", providers=("TEST",),
        corridor_km=100.0, verbose=False, max_workers=max_workers,
    )

    by_id = {r["box_id"]: r for r in manifest["results"]}
    assert by_id[seeded_id]["status"] == "skipped_existing"

    downloaded = _downloaded_station_set(tmp_path / "ev" / "boxes")
    counts = {}
    for _, sta in downloaded:
        counts[sta] = counts.get(sta, 0) + 1

    # Each station on disk exactly once, wherever it happens to live.
    assert counts == {"AAA": 1, "BBB": 1, "CCC": 1}
    # And the fresh box re-downloaded nothing the seeded box already had.
    assert by_id[fresh_id]["mseed_files"] == 0


def test_partially_downloaded_box_is_not_pre_registered(
    tmp_path, monkeypatch, make_track
):
    """Only boxes that will actually be skipped get pre-registered. A box with
    waveforms but no StationXML is not skipped, so it must still be able to
    claim and complete rather than being silently starved."""
    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    partial = tmp_path / "ev" / "boxes" / "box_000"
    (partial / "waveforms").mkdir(parents=True)
    (partial / "stations").mkdir(parents=True)          # no .xml -> not skipped
    (partial / "waveforms" / "ZZ.AAA..HHZ.mseed").write_text("x")

    manifest = download_boxes(
        [_request("box_000")], track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False, max_workers=1,
    )

    box = manifest["results"][0]
    assert box["status"] == "ok"          # ran, not skipped
    assert box["claimed_station_count"] == 3


# --------------------------------------------------------------------------- #
# Provider selection, capability and excluded networks
# --------------------------------------------------------------------------- #

def _socal_requests(n_boxes=1):
    """Boxes over Southern California, where auto selection has real providers."""
    return [
        {
            "box_id": f"box_{i:03d}",
            "lat_min": 33.0, "lat_max": 35.5,
            "lon_min": -119.0, "lon_max": -116.5,
            "t_start_utc": datetime(2020, 1, 1, 0, 0, 0, tzinfo=timezone.utc),
            "t_end_utc": datetime(2020, 1, 1, 0, 10, 0, tzinfo=timezone.utc),
        }
        for i in range(n_boxes)
    ]


def _patch_per_provider(monkeypatch, stations_by_provider, mdl=FakeMassDownloader):
    """
    Give each provider its own station list.

    The shared fake returns the same inventory to everyone, which cannot express
    "only this provider reported that station" -- the thing provenance and the
    obtainability split turn on.
    """
    monkeypatch.setattr(
        "groundtrack.download.Client",
        lambda name, **kw: FakeFDSNClient(stations_by_provider.get(name, [])),
    )
    monkeypatch.setattr("groundtrack.download.MassDownloader", mdl)


def test_synthetic_and_test_networks_are_never_downloaded(
    tmp_path, monkeypatch, make_track
):
    """
    SY is the FDSN-reserved code for synthetic seismograms and EARTHSCOPE serves
    thousands of them at real coordinates. Nothing else would stop one being
    treated as a candidate detection.
    """
    _patch_clients(
        monkeypatch,
        [("SY", "FAKE", 0.2, 2.0), ("XX", "TEST", 0.3, 5.0), ("ZZ", "REAL", 0.4, 8.0)],
    )
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        _overlapping_requests(1), track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False, max_workers=1,
    )

    downloaded = {sta for _, sta in _downloaded_station_set(tmp_path / "ev" / "boxes")}
    assert downloaded == {"REAL"}

    box = manifest["results"][0]
    assert sorted(box["excluded_network_stations"]) == ["SY.FAKE", "XX.TEST"]


def test_synthetic_networks_excluded_even_when_provider_named_explicitly(
    tmp_path, monkeypatch, make_track
):
    """Naming the host provider does not make its synthetic networks downloadable."""
    _patch_clients(monkeypatch, [("SY", "FAKE", 0.2, 2.0)])
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    download_boxes(
        _overlapping_requests(1), track, output_base=tmp_path, event_name="ev",
        providers=("EARTHSCOPE",), corridor_km=100.0, verbose=False, max_workers=1,
    )

    assert _downloaded_station_set(tmp_path / "ev" / "boxes") == set()


def test_station_only_from_a_metadata_only_provider_is_not_claimed(
    tmp_path, monkeypatch, make_track
):
    """
    KAGSR and USP serve station metadata but no waveforms. Claiming a station
    only they reported would take ownership that can never be honoured, and the
    claim would stop every other box from trying.
    """
    _patch_per_provider(monkeypatch, {"KAGSR": [("ZZ", "ONLYMETA", 0.2, 2.0)]})
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        _overlapping_requests(1), track, output_base=tmp_path, event_name="ev",
        providers=("KAGSR",), corridor_km=100.0, verbose=False, max_workers=1,
    )

    box = manifest["results"][0]
    assert box["claimed_station_count"] == 0
    assert box["discovered_not_obtainable"] == ["ZZ.ONLYMETA"]
    assert manifest["unique_stations_claimed"] == 0
    # Still reported as near the box: it is a real station, just unobtainable.
    assert box["filtered_station_count"] == 1


def test_station_from_both_provider_kinds_is_claimed_normally(
    tmp_path, monkeypatch, make_track
):
    _patch_per_provider(
        monkeypatch,
        {
            "KAGSR": [("ZZ", "SHARED", 0.2, 2.0)],
            "EARTHSCOPE": [("ZZ", "SHARED", 0.2, 2.0)],
        },
    )
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        _overlapping_requests(1), track, output_base=tmp_path, event_name="ev",
        providers=("KAGSR", "EARTHSCOPE"), corridor_km=100.0, verbose=False,
        max_workers=1,
    )

    box = manifest["results"][0]
    assert box["claimed_station_count"] == 1
    assert box["discovered_not_obtainable"] == []
    downloaded = {sta for _, sta in _downloaded_station_set(tmp_path / "ev" / "boxes")}
    assert downloaded == {"SHARED"}


def test_metadata_only_provider_still_contributes_to_discovery(
    tmp_path, monkeypatch, make_track
):
    """
    "Instruments exist near this corridor" is a real result even when the
    waveforms cannot be fetched, so these providers are still queried.
    """
    _patch_per_provider(
        monkeypatch,
        {
            "KAGSR": [("ZZ", "METAONLY", 0.2, 2.0)],
            "EARTHSCOPE": [("ZZ", "NORMAL", 0.3, 5.0)],
        },
    )
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        _overlapping_requests(1), track, output_base=tmp_path, event_name="ev",
        providers=("KAGSR", "EARTHSCOPE"), corridor_km=100.0, verbose=False,
        max_workers=1,
    )

    box = manifest["results"][0]
    # Both appear as nearby stations; only one is obtainable.
    assert box["filtered_station_count"] == 2
    assert box["discovered_not_obtainable"] == ["ZZ.METAONLY"]
    assert box["claimed_station_count"] == 1

    stations_dir = tmp_path / "ev" / "boxes" / "box_000" / "stations"
    assert (stations_dir / "KAGSR_stations.xml").exists()


def test_manifest_records_provider_selection_per_box(
    tmp_path, monkeypatch, make_track
):
    """
    A box returning nothing must be distinguishable from a box where the one
    relevant provider was never asked.
    """
    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        _overlapping_requests(2), track, output_base=tmp_path, event_name="ev",
        providers=("SCEDC",), corridor_km=100.0, verbose=False, max_workers=1,
    )

    assert manifest["provider_selection_mode"] == "explicit"
    assert manifest["provider_regions_generated_utc"]

    for box in manifest["results"]:
        assert box["providers_queried"] == ["SCEDC"]
        # Nothing was skipped *by region*: the caller chose the list. Reporting
        # the rest of the inventory here would describe that choice wrongly.
        assert box["providers_skipped_by_region"] == []


def test_provider_that_fails_to_initialize_is_not_reported_as_queried(
    tmp_path, monkeypatch, make_track
):
    """
    The manifest must not assert a query that never happened. A provider whose
    client could not be built is absent from providers_queried rather than
    silently listed alongside the ones that were actually reached.
    """
    def flaky(name, **kw):
        if name == "NCEDC":
            raise RuntimeError("simulated init failure")
        return FakeFDSNClient(SHARED_STATIONS)

    monkeypatch.setattr("groundtrack.download.Client", flaky)
    monkeypatch.setattr("groundtrack.download.MassDownloader", FakeMassDownloader)
    track = make_track(lat=34.0, lon_start=-119.0, lon_step=0.05, n=40)

    manifest = download_boxes(
        _socal_requests(1), track, output_base=tmp_path, event_name="ev",
        providers=("SCEDC", "NCEDC"), corridor_km=100.0, verbose=False,
        max_workers=1,
    )

    queried = manifest["results"][0]["providers_queried"]
    assert "SCEDC" in queried
    assert "NCEDC" not in queried


def test_auto_selection_queries_only_region_relevant_providers(
    tmp_path, monkeypatch, make_track
):
    """Auto mode end to end: a Californian corridor must not query Italy."""
    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=34.0, lon_start=-119.0, lon_step=0.05, n=40)

    manifest = download_boxes(
        _socal_requests(1), track, output_base=tmp_path, event_name="ev",
        corridor_km=100.0, verbose=False, max_workers=1,
    )

    assert manifest["provider_selection_mode"] == "auto"
    box = manifest["results"][0]
    assert "EARTHSCOPE" in box["providers_queried"]
    assert "INGV" not in box["providers_queried"]
    assert "INGV" in box["providers_skipped_by_region"]


def test_extra_providers_are_added_to_auto_selection(
    tmp_path, monkeypatch, make_track
):
    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=34.0, lon_start=-119.0, lon_step=0.05, n=40)

    manifest = download_boxes(
        _socal_requests(1), track, output_base=tmp_path, event_name="ev",
        extra_providers=("RASPISHAKE",), corridor_km=100.0, verbose=False,
        max_workers=1,
    )

    box = manifest["results"][0]
    assert box["providers_queried"][-1] == "RASPISHAKE"
    assert "EARTHSCOPE" in box["providers_queried"]
    assert manifest["extra_providers"] == ["RASPISHAKE"]


def test_providers_none_behaves_as_auto(tmp_path, monkeypatch, make_track):
    """It used to yield an empty provider list, so the run downloaded nothing."""
    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=34.0, lon_start=-119.0, lon_step=0.05, n=40)

    manifest = download_boxes(
        _socal_requests(1), track, output_base=tmp_path, event_name="ev",
        providers=None, corridor_km=100.0, verbose=False, max_workers=1,
    )

    assert manifest["provider_selection_mode"] == "auto"
    assert manifest["results"][0]["providers_queried"]


def test_verbose_run_completes(tmp_path, monkeypatch, make_track, capsys):
    """
    verbose=True is the library default, so these print paths are what real users
    hit, yet every other test runs with verbose=False. A stale f-string in one of
    them would raise for every default run and be invisible to the suite. This
    exercises the noisy path end to end, including the branches that only fire
    when something notable happened (excluded networks, unobtainable stations).
    """
    _patch_per_provider(
        monkeypatch,
        {
            "SCEDC": [("ZZ", "AAA", 33.6, -118.1), ("SY", "SYNTH", 33.7, -118.2)],
            "KAGSR": [("ZZ", "METAONLY", 33.8, -118.3)],
        },
    )
    track = make_track(lat=34.0, lon_start=-119.0, lon_step=0.05, n=40)

    manifest = download_boxes(
        _socal_requests(2), track, output_base=tmp_path, event_name="ev",
        providers=("SCEDC", "KAGSR"), corridor_km=200.0, verbose=True,
        max_workers=1,
    )

    out = capsys.readouterr().out
    assert "Download Summary" in out
    assert "reserved networks" in out          # excluded-network branch
    assert "without a waveform service" in out  # unobtainable branch
    assert manifest["ok"] == 2


def test_provider_provenance_falls_back_safely():
    """
    Provenance drives which stations may be claimed, so a filename it cannot
    attribute must yield "unknown" rather than a wrong provider. MassDownloader
    also writes {network}.{station}.xml into the same directory, which must not
    be mistaken for a provider inventory file.
    """
    from groundtrack.download import _provider_from_stationxml, _providers_by_station

    assert _provider_from_stationxml("SCEDC_stations.xml") == "SCEDC"
    assert _provider_from_stationxml("/a/b/KAGSR_stations.xml") == "KAGSR"
    assert _provider_from_stationxml(None) is None
    assert _provider_from_stationxml("") is None
    assert _provider_from_stationxml("CI.SMI.xml") is None      # MassDownloader output
    assert _provider_from_stationxml("_stations.xml") is None   # empty provider name

    rows = [
        {"network": "ZZ", "station": "AAA", "source_xml": "SCEDC_stations.xml"},
        {"network": "ZZ", "station": "BBB", "source_xml": "CI.SMI.xml"},   # unattributable
        {"network": "ZZ", "station": "CCC"},                                # no provenance
    ]
    by_station = _providers_by_station(rows)
    assert by_station == {("ZZ", "AAA"): {"SCEDC"}}


def test_station_without_provenance_is_still_claimable(tmp_path, monkeypatch, make_track):
    """
    Unattributable provenance must not be read as "no provider can serve this".
    Failing open keeps the station on its normal path; failing closed would drop
    real data on a filename quirk.
    """
    from groundtrack.download import _split_obtainable

    stations = [{"network": "ZZ", "station": "AAA"}]
    obtainable, not_obtainable = _split_obtainable(stations, {})
    assert obtainable == stations
    assert not_obtainable == []


# --------------------------------------------------------------------------- #
# Per-provider concurrency limit
# --------------------------------------------------------------------------- #

class _PeakRecorder:
    """Counts calls currently inside a block, and the most ever seen at once."""

    def __init__(self):
        import threading
        self._lock = threading.Lock()
        self.current = 0
        self.peak = 0
        self.calls = 0

    def __enter__(self):
        with self._lock:
            self.current += 1
            self.calls += 1
            self.peak = max(self.peak, self.current)

    def __exit__(self, *exc):
        with self._lock:
            self.current -= 1


class _SlowClient:
    """Each request method sleeps briefly inside the recorder, like a real HTTP call."""

    def __init__(self, *recorders, delay=0.05):
        self._recorders = recorders
        self._delay = delay

    def _request(self, value):
        import time
        from contextlib import ExitStack
        with ExitStack() as stack:
            for r in self._recorders:
                stack.enter_context(r)
            time.sleep(self._delay)
        return value

    def get_stations(self, *args, **kwargs):
        return self._request("stations")

    def get_stations_bulk(self, *args, **kwargs):
        return self._request("stations_bulk")

    def get_waveforms_bulk(self, *args, **kwargs):
        return self._request("waveforms_bulk")


def _call_from_threads(calls, timeout=10.0):
    """
    Run each zero-argument callable on its own thread and return the results.

    Daemon threads joined with a timeout, not a ThreadPoolExecutor: an executor
    waits for its threads on exit, so a deadlocked gate would hang the suite
    instead of failing the test.
    """
    import threading
    import time

    results = [None] * len(calls)
    errors = []

    def run(i, call):
        try:
            results[i] = call()
        except Exception as e:
            errors.append(e)

    threads = [
        threading.Thread(target=run, args=(i, c), daemon=True)
        for i, c in enumerate(calls)
    ]
    for t in threads:
        t.start()
    deadline = time.monotonic() + timeout
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    stuck = sum(t.is_alive() for t in threads)
    if stuck:
        pytest.fail(f"{stuck} of {len(threads)} calls still blocked after {timeout}s (deadlock?)")
    if errors:
        raise errors[0]
    return results


def test_gate_bounds_concurrent_requests_to_one_client():
    import threading
    from groundtrack.download import _limit_concurrency

    recorder = _PeakRecorder()
    client = _limit_concurrency(_SlowClient(recorder), threading.BoundedSemaphore(3))

    results = _call_from_threads([client.get_stations] * 10)

    assert results == ["stations"] * 10
    assert recorder.calls == 10
    assert recorder.peak == 3


def test_gate_is_shared_across_all_request_methods():
    """Inventory, waveform and StationXML requests all count against one limit."""
    import threading
    from groundtrack.download import _limit_concurrency

    recorder = _PeakRecorder()
    client = _limit_concurrency(_SlowClient(recorder), threading.BoundedSemaphore(3))

    _call_from_threads(
        [client.get_stations, client.get_stations_bulk, client.get_waveforms_bulk] * 4
    )

    assert recorder.calls == 12
    assert recorder.peak == 3


def test_providers_are_limited_independently():
    """Load on one provider must not hold back requests to another."""
    import threading
    from groundtrack.download import _limit_concurrency

    overall = _PeakRecorder()
    a_rec, b_rec = _PeakRecorder(), _PeakRecorder()
    a = _limit_concurrency(_SlowClient(a_rec, overall, delay=0.2), threading.BoundedSemaphore(3))
    b = _limit_concurrency(_SlowClient(b_rec, overall, delay=0.2), threading.BoundedSemaphore(3))

    _call_from_threads([a.get_stations] * 3 + [b.get_stations] * 3)

    assert a_rec.peak == 3
    assert b_rec.peak == 3
    assert overall.peak == 6


def test_gate_releases_its_permit_when_the_request_raises():
    import threading
    from groundtrack.download import _limit_concurrency

    class Failing:
        def get_stations(self, *args, **kwargs):
            raise ValueError("provider said no")

    permits = threading.BoundedSemaphore(3)
    client = _limit_concurrency(Failing(), permits)

    for _ in range(5):
        with pytest.raises(ValueError, match="provider said no"):
            client.get_stations()

    # All three permits are free again: nothing leaked.
    assert all(permits.acquire(blocking=False) for _ in range(3))
    assert not permits.acquire(blocking=False)


def test_nested_gated_call_does_not_deadlock():
    """
    ObsPy's get_waveforms_bulk(attach_response=True) calls self.get_stations.
    With every permit held by such a call, a non-reentrant gate would wait
    forever for a permit its own thread holds.
    """
    import threading
    from groundtrack.download import _limit_concurrency

    recorder = _PeakRecorder()

    class Nesting(_SlowClient):
        def get_waveforms_bulk(self, *args, **kwargs):
            self._request(None)
            return self.get_stations()

    client = _limit_concurrency(Nesting(recorder, delay=0.02), threading.BoundedSemaphore(3))

    # _call_from_threads gives up after a timeout, so a regression fails, not hangs.
    results = _call_from_threads([client.get_waveforms_bulk] * 8, timeout=3.0)

    assert results == ["stations"] * 8
    assert recorder.peak <= 3


def test_gate_passes_arguments_and_results_through_unchanged():
    import threading
    from groundtrack.download import _limit_concurrency

    class Echo:
        def get_stations(self, *args, **kwargs):
            return args, kwargs

    client = _limit_concurrency(Echo(), threading.BoundedSemaphore(3))

    assert client.get_stations(1, 2, level="station") == ((1, 2), {"level": "station"})
    # Methods a fake does not define are not invented.
    assert not hasattr(client, "get_stations_bulk")
    assert not hasattr(client, "get_waveforms_bulk")


class _CountingClient(FakeFDSNClient):
    """FakeFDSNClient whose every request is slow and recorded."""

    def __init__(self, stations, recorder, delay=0.03):
        super().__init__(stations)
        self._recorder = recorder
        self._delay = delay

    def _slow(self):
        import time
        with self._recorder:
            time.sleep(self._delay)

    def get_stations(self, **kwargs):
        self._slow()
        return super().get_stations(**kwargs)

    def get_stations_bulk(self, *args, **kwargs):
        self._slow()

    def get_waveforms_bulk(self, *args, **kwargs):
        self._slow()


class _ThreadedMassDownloader(FakeMassDownloader):
    """
    FakeMassDownloader never calls its clients, so it cannot show what reaches
    a provider. This one does, the way ObsPy does: providers one after another,
    each hit from a pool of threads_per_client threads, then files are written.
    """

    def download(self, domain, restrictions, mseed_storage=None,
                 stationxml_storage=None, threads_per_client=3):
        from concurrent.futures import ThreadPoolExecutor
        for client in self.providers:
            with ThreadPoolExecutor(max_workers=threads_per_client) as pool:
                list(pool.map(lambda _: client.get_waveforms_bulk([]), range(threads_per_client)))
                list(pool.map(lambda _: client.get_stations_bulk([]), range(threads_per_client)))
        super().download(domain, restrictions, mseed_storage=mseed_storage,
                         stationxml_storage=stationxml_storage,
                         threads_per_client=threads_per_client)


def _patch_counting_clients(monkeypatch, recorder):
    monkeypatch.setattr(
        "groundtrack.download.Client",
        lambda name, **kw: _CountingClient(SHARED_STATIONS, recorder),
    )
    monkeypatch.setattr("groundtrack.download.MassDownloader", _ThreadedMassDownloader)


def test_run_never_exceeds_the_provider_limit(tmp_path, monkeypatch, make_track):
    """
    Six overlapping boxes, four at a time, three threads each: up to twelve
    requests could reach the one shared provider. The run must hold it to the
    limit across inventory, waveform and StationXML requests alike.
    """
    from groundtrack.providers import PROVIDER_CONCURRENCY_LIMIT

    recorder = _PeakRecorder()
    _patch_counting_clients(monkeypatch, recorder)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        _overlapping_requests(6), track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False,
        max_workers=4, threads_per_client=3,
    )

    assert manifest["failed"] == 0
    assert recorder.peak <= PROVIDER_CONCURRENCY_LIMIT
    # The limit was actually reached, so the test would notice it being exceeded.
    assert recorder.peak == PROVIDER_CONCURRENCY_LIMIT


def test_limit_does_not_change_what_is_downloaded(tmp_path, monkeypatch, make_track):
    """A contended run downloads the same stations as a fully sequential one."""
    track = make_track(lat=0.0, lon_step=0.5, n=40)
    runs = {}
    for label, workers, threads in (("sequential", 1, 1), ("contended", 4, 3)):
        _patch_counting_clients(monkeypatch, _PeakRecorder())
        manifest = download_boxes(
            _overlapping_requests(6), track, output_base=tmp_path / label,
            event_name="ev", providers=("TEST",), corridor_km=100.0,
            verbose=False, max_workers=workers, threads_per_client=threads,
        )
        boxes_root = tmp_path / label / "ev" / "boxes"
        runs[label] = (
            {station for _, station in _downloaded_station_set(boxes_root)},
            sum(r["claimed_station_count"] for r in manifest["results"]),
            manifest["unique_stations_claimed"],
        )

    assert runs["contended"] == runs["sequential"]
    assert runs["sequential"][0] == {"AAA", "BBB", "CCC"}


def test_manifest_records_provider_concurrency_limit(tmp_path, monkeypatch, make_track):
    from groundtrack.providers import PROVIDER_CONCURRENCY_LIMIT

    _patch_clients(monkeypatch, SHARED_STATIONS)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        [_request()], track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False,
    )

    assert manifest["provider_concurrency_limit"] == PROVIDER_CONCURRENCY_LIMIT == 3


def test_mass_downloader_only_calls_gated_client_methods():
    """
    The limit holds only if every request MassDownloader makes goes through a
    gated method. Scan ObsPy's mass_downloader source for any call to a public
    Client method (through any variable name) and require it to be gated. A
    future ObsPy calling, say, get_waveforms would bypass the limit silently;
    this makes it fail loudly instead.
    """
    import inspect
    import pathlib
    import re

    import obspy.clients.fdsn.mass_downloader as mass_downloader
    from obspy.clients.fdsn import Client

    from groundtrack.download import _GATED_CLIENT_METHODS

    client_api = {
        name for name, member in inspect.getmembers(Client, callable)
        if not name.startswith("_")
    } | {"_download"}

    called = set()
    for path in pathlib.Path(mass_downloader.__file__).parent.glob("*.py"):
        called |= set(re.findall(r"\.(\w+)\s*\(", path.read_text())) & client_api

    # Guard the scan itself: if it finds nothing, it is not looking properly.
    assert "get_waveforms_bulk" in called

    ungated = called - set(_GATED_CLIENT_METHODS)
    assert not ungated, (
        f"ObsPy's MassDownloader now calls Client.{sorted(ungated)}, which "
        f"groundtrack.download._GATED_CLIENT_METHODS does not gate. Add it there, "
        f"or those requests bypass the per-provider concurrency limit."
    )


def test_providers_on_one_server_share_the_limit(tmp_path, monkeypatch, make_track):
    """
    IRISPH5 is a distinct provider on EarthScope's server. Named together, the
    two must share one allowance, or that server sees twice the limit.
    """
    from groundtrack.providers import PROVIDER_CONCURRENCY_LIMIT

    recorder = _PeakRecorder()

    def same_server(name, **kw):
        client = _CountingClient(SHARED_STATIONS, recorder)
        client.base_url = "https://service.example.org"
        return client

    monkeypatch.setattr("groundtrack.download.Client", same_server)
    monkeypatch.setattr("groundtrack.download.MassDownloader", _ThreadedMassDownloader)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes(
        _overlapping_requests(6), track, output_base=tmp_path, event_name="ev",
        providers=("ONE", "TWO"), corridor_km=100.0, verbose=False,
        max_workers=4, threads_per_client=3,
    )

    assert manifest["failed"] == 0
    assert recorder.peak == PROVIDER_CONCURRENCY_LIMIT


# --------------------------------------------------------------------------- #
# station selection inside MassDownloader
# --------------------------------------------------------------------------- #

class _RecordingMassDownloader(FakeMassDownloader):
    """Keeps every Restrictions object it is handed, so a test can check what
    download_boxes actually asked MassDownloader for."""

    seen = []

    def download(self, domain, restrictions, **kwargs):
        type(self).seen.append(restrictions)
        return super().download(domain, restrictions, **kwargs)


def _run_and_capture_restrictions(tmp_path, monkeypatch, make_track, **kwargs):
    _RecordingMassDownloader.seen = []
    _patch_clients(monkeypatch, STATIONS, mdl=_RecordingMassDownloader)
    track = make_track(lat=0.0, lon_step=0.5, n=40)
    manifest = download_boxes(
        [_request()], track, output_base=tmp_path, event_name="ev",
        providers=("TEST",), corridor_km=100.0, verbose=False, **kwargs,
    )
    assert len(_RecordingMassDownloader.seen) == 1
    return manifest, _RecordingMassDownloader.seen[0]


@pytest.mark.parametrize(
    "available, expected",
    [
        # Only at a code the old default lacked: must still be selected.
        (["01"], ["01"]),
        # Only at a rare code no list would name: the trailing "*" catches it.
        (["FB"], ["FB"]),
        # Several locations: still exactly one, and the conventional code wins.
        (["01", ""], [""]),
        (["10", "00"], ["00"]),
        (["02", "01"], ["01"]),
    ],
)
def test_default_location_priorities_select_one_location_and_never_none(
    available, expected
):
    # Use ObsPy's own selection function, not the fake MassDownloader, so this
    # checks what a real run picks from a station's channel list.
    from types import SimpleNamespace
    from obspy.clients.fdsn.mass_downloader.utils import filter_channel_priority

    channels = [SimpleNamespace(location=loc) for loc in available]
    picked = filter_channel_priority(
        channels, key="location", priorities=list(DEFAULT_LOCATION_PRIORITIES)
    )

    assert [c.location for c in picked] == expected


def test_download_boxes_passes_default_location_priorities(
    tmp_path, monkeypatch, make_track
):
    manifest, restrictions = _run_and_capture_restrictions(
        tmp_path, monkeypatch, make_track
    )

    assert list(restrictions.location_priorities) == list(DEFAULT_LOCATION_PRIORITIES)
    assert manifest["location_priorities"] == list(DEFAULT_LOCATION_PRIORITIES)


def test_explicit_location_priorities_are_used_verbatim(
    tmp_path, monkeypatch, make_track
):
    _, restrictions = _run_and_capture_restrictions(
        tmp_path, monkeypatch, make_track, location_priorities=("00",)
    )

    assert list(restrictions.location_priorities) == ["00"]


def test_run_pipeline_and_download_boxes_share_the_location_default():
    import inspect
    from groundtrack.pipeline import run_pipeline

    for fn in (run_pipeline, download_boxes):
        default = inspect.signature(fn).parameters["location_priorities"].default
        assert default == DEFAULT_LOCATION_PRIORITIES, fn.__name__


# --------------------------------------------------------------------------- #
# Long station lists are split so no provider rejects the request (0.8.0)
# --------------------------------------------------------------------------- #

from groundtrack.download import _URL_FIXED_OVERHEAD_BYTES, _request_url_bytes, _station_groups


def _rows(n, networks=("AA", "BB", "CC")):
    return [{"network": networks[i % len(networks)], "station": f"S{i:04d}"} for i in range(n)]


def _budget(extra):
    """A URL budget leaving `extra` bytes for the encoded network= and station= values."""
    return _URL_FIXED_OVERHEAD_BYTES + extra


def _estimate(group):
    return _request_url_bytes({s["network"] for s in group}, {s["station"] for s in group})


def test_station_groups_keeps_a_list_that_fits_whole_and_in_order():
    rows = _rows(150)
    assert _estimate(rows) <= 2000
    assert _station_groups(rows) == [rows]          # same list, same order, one request


def test_station_groups_splits_a_long_list_by_network():
    rows = _rows(25)
    # 10 five-character codes plus 9 encoded commas (%2C) is 77 bytes, and one network 2.
    groups = _station_groups(rows, budget=_budget(79))
    assert [len({s["station"] for s in g}) for g in groups] == [9, 9, 7]
    flat = [(s["network"], s["station"]) for g in groups for s in g]
    assert sorted(flat) == sorted((s["network"], s["station"]) for s in rows)
    assert len(flat) == len(set(flat))
    assert flat == sorted(flat)                    # network-grouped
    assert all(_estimate(g) <= _budget(79) for g in groups)


@pytest.mark.parametrize("code_len, max_codes", [(3, 266), (5, 200)])
def test_station_groups_respects_the_budget_for_short_and_long_codes(code_len, max_codes):
    rows = [{"network": "XX", "station": f"{i:0{code_len}d}"} for i in range(900)]
    groups = _station_groups(rows)
    # Short codes fit more per request than long ones.
    assert max(len(g) for g in groups) == max_codes
    assert all(_estimate(g) <= 2000 for g in groups)
    # Each cut was forced: the next station would not have fit.
    for g, nxt in zip(groups, groups[1:]):
        assert _estimate(g + nxt[:1]) > 2000
    assert sum(len(g) for g in groups) == len(rows)


def test_station_groups_counts_many_networks_against_the_budget():
    nets = tuple(f"N{i:02d}" for i in range(60))
    rows = [{"network": nets[i % 60], "station": f"S{i:04d}"} for i in range(400)]
    groups = _station_groups(rows)
    assert len(groups) > 1
    assert all(_estimate(g) <= 2000 for g in groups)
    assert sorted((s["network"], s["station"]) for g in groups for s in g) == \
        sorted((s["network"], s["station"]) for s in rows)


def test_station_groups_gives_an_oversized_station_its_own_part():
    rows = [{"network": "AA", "station": "A"}, {"network": "AA", "station": "B"}]
    assert _station_groups(rows, budget=_budget(1)) == [[rows[0]], [rows[1]]]


def test_station_groups_counts_a_code_shared_by_two_networks_once():
    rows = [{"network": "AA", "station": "X"}, {"network": "BB", "station": "X"}, {"network": "AA", "station": "Y"}]
    # "AA%2CBB" is 7 bytes and "X%2CY" 5.
    assert _station_groups(rows, budget=_budget(12)) == [rows]


def test_url_estimate_is_never_below_the_url_obspy_builds(monkeypatch):
    """Build the availability URL MassDownloader would send, offline, for every
    provider a box can query, and check the estimate is at least its length."""
    from obspy import UTCDateTime
    from obspy.clients.fdsn import Client
    from obspy.clients.fdsn.mass_downloader import RectangularDomain
    from groundtrack.providers import INVENTORY

    def no_network(*a, **k):
        raise AssertionError("this test must not touch the network")
    monkeypatch.setattr("socket.socket.connect", no_network)

    group = _rows(150, networks=("AA", "BBB", "C1", "XYZ12"))
    networks = ",".join(sorted({s["network"] for s in group}))
    codes = ",".join(sorted({s["station"] for s in group}))
    # Bounds with as many digits as Python prints for a float.
    domain = RectangularDomain(minlatitude=-12.123456789012345, maxlatitude=-11.987654321098765,
                               minlongitude=-179.12345678901234, maxlongitude=-178.98765432109876)
    for name in sorted(INVENTORY | {"EARTHSCOPE"}):
        client = Client(name, _discover_services=False)
        urls = []

        def capture(url, *a, **k):
            urls.append(url)
            raise KeyError("captured")
        client._download = capture
        args = dict(network=networks, station=codes, location=None, channel=None,
                    starttime=UTCDateTime("2024-04-02T08:27:00"), endtime=UTCDateTime("2024-04-02T09:45:00"),
                    level="channel", matchtimeseries=True, format="text")
        args.update(domain.get_query_parameters())
        with pytest.raises(KeyError):
            client.get_stations(**args)
        assert len(urls[0].encode()) <= _estimate(group), name


def _many_stations(n):
    # n stations a few km off an equator track, all within the corridor
    return [("N%d" % (i % 3), f"S{i:03d}", 0.2, 0.5 + 0.1 * i) for i in range(n)]


class RecordingMDL(FakeMassDownloader):
    calls = []

    def download(self, domain, restrictions, **kw):
        RecordingMDL.calls.append((restrictions.network, restrictions.station))
        return super().download(domain, restrictions, **kw)


def test_box_over_the_limit_is_downloaded_in_parts(tmp_path, monkeypatch, make_track):
    RecordingMDL.calls = []
    # Room for four 4-character codes and two networks ("N0%2CN1").
    monkeypatch.setattr("groundtrack.download.MAX_REQUEST_URL_BYTES", _budget(32))
    _patch_clients(monkeypatch, _many_stations(10), mdl=RecordingMDL)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes([_request()], track, output_base=tmp_path, event_name="ev",
                              providers=("TEST",), corridor_km=100.0, verbose=False)

    assert len(RecordingMDL.calls) == 3
    assert all(len(sta.split(",")) <= 4 for _, sta in RecordingMDL.calls)
    requested = [c for _, sta in RecordingMDL.calls for c in sta.split(",")]
    assert sorted(requested) == sorted(f"S{i:03d}" for i in range(10))
    box = manifest["results"][0]
    assert box["request_parts"] == 3
    assert box["mseed_files"] == 10
    assert box["claimed_not_downloaded"] == []
    assert all(_request_url_bytes(net.split(","), sta.split(",")) <= _budget(32)
               for net, sta in RecordingMDL.calls)
    assert manifest["max_request_url_bytes"] == _budget(32)


def test_box_under_the_limit_is_one_request_as_before(tmp_path, monkeypatch, make_track):
    RecordingMDL.calls = []
    _patch_clients(monkeypatch, _many_stations(10), mdl=RecordingMDL)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes([_request()], track, output_base=tmp_path, event_name="ev",
                              providers=("TEST",), corridor_km=100.0, verbose=False)

    assert RecordingMDL.calls == [("N0,N1,N2", ",".join(f"S{i:03d}" for i in range(10)))]
    assert manifest["results"][0]["request_parts"] == 1


def test_a_failing_part_releases_only_its_own_unwritten_claims(tmp_path, monkeypatch, make_track):
    class SecondPartFails(FakeMassDownloader):
        n = 0

        def download(self, domain, restrictions, **kw):
            SecondPartFails.n += 1
            if SecondPartFails.n == 2:
                raise RuntimeError("provider rejected the request")
            return super().download(domain, restrictions, **kw)

    monkeypatch.setattr("groundtrack.download.MAX_REQUEST_URL_BYTES", _budget(32))
    _patch_clients(monkeypatch, _many_stations(10), mdl=SecondPartFails)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes([_request()], track, output_base=tmp_path, event_name="ev",
                              providers=("TEST",), corridor_km=100.0, verbose=False)

    box = manifest["results"][0]
    assert box["request_parts"] == 3
    assert box["mseed_files"] == 6                         # parts 1 and 3
    assert len(box["claimed_not_downloaded"]) == 4         # exactly part 2's stations
    assert "provider rejected the request" in box["download_error"]


def test_a_part_matching_another_parts_station_does_not_fail(tmp_path, monkeypatch, make_track):
    """Network AA spans two parts, so part 2's network x station request also
    matches AA stations claimed in part 1; those must be skipped, not crash it."""
    stations = [("AA", "A1", 0.2, 1.0), ("AA", "A2", 0.2, 1.5), ("AA", "A3", 0.2, 2.0), ("AA", "X", 0.2, 2.5),
                ("AA", "Z0", 0.2, 3.0), ("BB", "A3", 0.2, 3.5), ("BB", "B2", 0.2, 4.0), ("BB", "X", 0.2, 4.5)]
    # Part 1 is AA's first four codes; part 2 (AA,BB x Z0,A3,B2) also matches AA.A3.
    monkeypatch.setattr("groundtrack.download.MAX_REQUEST_URL_BYTES", _budget(20))
    _patch_clients(monkeypatch, stations)
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes([_request()], track, output_base=tmp_path, event_name="ev",
                              providers=("TEST",), corridor_km=100.0, verbose=False)

    box = manifest["results"][0]
    assert box["request_parts"] == 3
    assert "download_error" not in box
    assert box["claimed_not_downloaded"] == []
    assert box["mseed_files"] == 8


def test_overlapping_boxes_split_in_parts_download_each_station_once(tmp_path, monkeypatch, make_track):
    """Two overlapping boxes, both split into parts: every station is downloaded
    under exactly one box, the one that claimed it, and every part asks for its
    own box's time window."""
    from obspy import UTCDateTime

    class BoundedClient(FakeFDSNClient):
        def get_stations(self, **kw):
            return FakeFDSNClient(
                [s for s in self._stations
                 if kw["minlatitude"] <= s[2] <= kw["maxlatitude"]
                 and kw["minlongitude"] <= s[3] <= kw["maxlongitude"]]
            ).get_stations(**kw)

    calls = []

    class PartRecorder(FakeMassDownloader):
        def download(self, domain, restrictions, **kw):
            calls.append((domain.minlongitude, restrictions.station,
                          restrictions.starttime, restrictions.endtime))
            return super().download(domain, restrictions, **kw)

    stations = [("N%d" % (i % 3), f"S{i:03d}", 0.2, 0.5 + 0.5 * i) for i in range(28)]   # lon 0.5..14.0
    monkeypatch.setattr("groundtrack.download.Client", lambda name, **kw: BoundedClient(stations))
    monkeypatch.setattr("groundtrack.download.MassDownloader", PartRecorder)
    monkeypatch.setattr("groundtrack.download.MAX_REQUEST_URL_BYTES", _budget(32))

    first = _request("box_000")
    second = dict(_request("box_001"), lon_min=5.0, lon_max=15.0,
                  t_start_utc=datetime(2020, 1, 1, 0, 5, 0, tzinfo=timezone.utc),
                  t_end_utc=datetime(2020, 1, 1, 0, 15, 0, tzinfo=timezone.utc))
    track = make_track(lat=0.0, lon_step=0.5, n=40)

    manifest = download_boxes([first, second], track, output_base=tmp_path, event_name="ev",
                              providers=("TEST",), corridor_km=100.0, verbose=False, max_workers=1)

    windows = {0.0: first, 5.0: second}
    assert {lon for lon, *_ in calls} == {0.0, 5.0}
    for lon, _, start, end in calls:
        assert start == UTCDateTime(windows[lon]["t_start_utc"])
        assert end == UTCDateTime(windows[lon]["t_end_utc"])

    # box_000 reaches the stations up to lon 10 first; box_001 gets only the rest.
    expected = {f"S{i:03d}": ("box_000" if 0.5 + 0.5 * i <= 10.0 else "box_001") for i in range(28)}
    on_disk = _downloaded_station_set(tmp_path / "ev" / "boxes")
    assert sorted(sta for _, sta in on_disk) == sorted(expected)          # each station exactly once
    assert {sta: box for box, sta in on_disk} == expected
    for lon, codes, *_ in calls:
        box = "box_000" if lon == 0.0 else "box_001"
        assert all(expected[c] == box for c in codes.split(","))

    by_id = {b["box_id"]: b for b in manifest["results"]}
    assert by_id["box_000"]["claimed_station_count"] == 20
    assert by_id["box_001"]["claimed_station_count"] == 8
    assert by_id["box_000"]["request_parts"] > 1 and by_id["box_001"]["request_parts"] > 1
    assert by_id["box_000"]["mseed_files"] == 20 and by_id["box_001"]["mseed_files"] == 8
    assert all(b["claimed_not_downloaded"] == [] for b in by_id.values())


def test_storage_skips_unclaimed_stations_with_true(tmp_path):
    from groundtrack.download import _make_mseed_storage
    storage = _make_mseed_storage({("AA", "A1")}, tmp_path)
    assert storage("AA", "X", "", "HHZ", None, None) is True
    assert storage("AA", "A1", "", "HHZ", None, None).endswith("AA.A1..HHZ.mseed")
