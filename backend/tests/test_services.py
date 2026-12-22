import asyncio
import base64
import hashlib
import json
import uuid
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest

from opus.config import settings
from opus.engines import prowlarr, qbittorrent, release_link, sabnzbd, slskd, watch
from opus.engines.base import EngineConfig, EngineError, EngineMode, ReleaseUnreachable
from opus.engines.catalog import SPEC_BY_NAME


class Creds:
    def get(self, engine, key):
        return "k"

    def has(self, engine, key):
        return True


@pytest.fixture(autouse=True)
def no_remembered_manifests():
    sabnzbd._MANIFESTS.clear()
    yield
    sabnzbd._MANIFESTS.clear()


@pytest.fixture
def route(monkeypatch):
    real = httpx.AsyncClient

    def install(handler):
        def client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return real(*args, **kwargs)
        monkeypatch.setattr(httpx, "AsyncClient", client)
    return install


def engine(kind, name, url, landing, mode="external"):
    return kind(SPEC_BY_NAME[name], EngineConfig(
        name=name, mode=mode, enabled_flag=True, url=url, landing_dir=landing), Creds())


@pytest.fixture
def peer():
    return {"engine": "slskd", "username": "peer1", "directory": "@@x\\Music\\Album (2001)",
            "files": [{"filename": "@@x\\Music\\Album (2001)\\01 A.flac", "size": 1},
                      {"filename": "@@x\\Music\\Album (2001)\\02 B.flac", "size": 1}]}


@pytest.fixture
def soulseek(route):
    batches, posted, deleted = {}, [], []

    def handler(request):
        path = request.url.path
        if path == "/api/v0/options":
            return httpx.Response(200, json={"directories": {"downloads": "/downloads"}})
        if path == "/api/v0/transfers/downloads/batches" and request.method == "POST":
            body = json.loads(request.content)
            posted.append(body)
            batches[body["id"]] = []
            return httpx.Response(201, json={"batch": {"id": body["id"]}, "failures": []})
        if path.startswith("/api/v0/transfers/downloads/batches/") and request.method == "GET":
            batch_id = path.rsplit("/", 1)[1]
            if batch_id not in batches:
                return httpx.Response(404)
            return httpx.Response(200, json={"transfers": batches[batch_id]})
        if request.method == "DELETE":
            deleted.append(path)
            return httpx.Response(204)
        return httpx.Response(404)
    route(handler)
    landing = f"{settings.landing_root}/soulseek"
    return engine(slskd.SlskdEngine, "slskd", "http://slskd:5030", landing), batches, posted, deleted


async def batch(eng, peer, namespace="music"):
    reference = await eng.reference(peer, namespace, uuid.uuid4().hex)
    return await eng.grab({**peer, "_prepared": reference}, namespace)


async def test_slskd_grabs_with_explicit_isolated_batch_destinations(soulseek, peer):
    eng, _, posted, _ = soulseek
    first, second = await asyncio.gather(batch(eng, peer), batch(eng, peer, "other"))
    assert first["landing"] != second["landing"]
    assert {body["options"]["destination"] for body in posted} == {
        first["destination"], second["destination"]}


async def test_slskd_cancel_removes_only_its_batch_transfers_and_files(soulseek, peer):
    eng, batches, _, deleted = soulseek
    ref = await batch(eng, peer)
    landed = Path(await eng.completed_path(ref))
    landed.mkdir(parents=True)
    for name in ref["files"]:
        (landed / name).write_text(name)
    batches[ref["batch"]] = [
        {"id": "t1", "filename": peer["files"][0]["filename"], "state": "Completed, Succeeded"},
        {"id": "t2", "filename": peer["files"][1]["filename"], "state": "InProgress"}]
    await eng.cancel(ref)
    assert sorted(deleted) == ["/api/v0/transfers/downloads/peer1/t1",
                               "/api/v0/transfers/downloads/peer1/t2"]
    assert not landed.exists()


async def test_concurrent_jobs_persist_distinct_folder_ownership_and_old_cleanup_keeps_new_files(soulseek, peer, monkeypatch):
    from opus import jobs
    from opus.models import Job
    from opus.db import SessionLocal
    from opus.settings_store import current_runtime

    eng, batches, posted, deleted = soulseek
    monkeypatch.setattr(jobs, "build_engine", lambda runtime, name: eng)
    runtime = await current_runtime()
    first, second = await asyncio.gather(
        jobs.start(runtime, peer, "music", "library"),
        jobs.start(runtime, {**peer, "username": "peer2"}, "other", "test"))
    assert len(posted) == 2
    assert first.landing_claim != second.landing_claim
    first_dir, second_dir = Path(first.landing_claim), Path(second.landing_claim)
    first_dir.mkdir(parents=True)
    second_dir.mkdir(parents=True)
    for name in first.job_ref["files"]:
        (second_dir / name).write_bytes(b"new acquisition")
    batches[first.id] = []
    batches[second.id] = [{"id": "new-transfer", "filename": peer["files"][0]["filename"]}]
    await jobs.cancel(runtime, first.id)
    assert deleted == []
    assert all((second_dir / name).read_bytes() == b"new acquisition" for name in first.job_ref["files"])
    async with SessionLocal() as session:
        assert await session.get(Job, first.id) is None
        assert (await session.get(Job, second.id)).landing_claim == second.landing_claim


async def test_a_bundled_engines_root_survives_batch_path_translation(route, peer):
    def handler(request):
        if request.url.path == "/api/v0/options":
            return httpx.Response(200, json={
                "directories": {"downloads": f"{settings.landing_root}/soulseek"}})
        return httpx.Response(201, json={"failures": []})
    route(handler)
    eng = engine(slskd.SlskdEngine, "slskd", "http://slskd:5030", settings.landing_root,
                 mode="bundled")
    ref = await batch(eng, peer)
    assert await eng.completed_path(ref) == str(Path(settings.landing_root, "soulseek", ref["destination"]))


async def test_legacy_upgrade_pins_transfer_ids_and_old_history_cannot_clean_the_current_owner(route, peer, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from opus import claims, jobs
    from opus.db import SessionLocal
    from opus.models import Job, JobState, Setting
    from opus.settings_store import current_runtime

    deleted = []

    def handler(request):
        path = request.url.path
        if path.endswith("/options"):
            return httpx.Response(200, json={"directories": {"downloads": "/downloads"}})
        if request.method == "DELETE":
            deleted.append(path)
            return httpx.Response(204)
        user = path.rsplit("/", 1)[1]
        return httpx.Response(200, json={"directories": [{"files": [
            {"id": user + "-transfer", "filename": peer["files"][0]["filename"]}]}]})

    route(handler)
    eng = engine(slskd.SlskdEngine, "slskd", "http://slskd:5030", f"{settings.landing_root}/soulseek")
    monkeypatch.setattr(claims, "build_engine", lambda runtime, name: eng)
    monkeypatch.setattr(jobs, "build_engine", lambda runtime, name: eng)
    ids = [uuid.uuid4().hex for _ in range(2)]
    async with SessionLocal() as session:
        for index, job_id in enumerate(ids):
            ref = {"username": f"peer{index}", "directory": peer["directory"],
                   "files": [file["filename"] for file in peer["files"]]}
            session.add(Job(id=job_id, engine="slskd", namespace="music", grab_ref=peer,
                            job_ref=ref, state=JobState.COMPLETE,
                            created_at=datetime.now(timezone.utc) + timedelta(seconds=index)))
        await session.commit()
    await claims.adopt()
    await claims.adopt()
    landing = Path(settings.landing_root, "soulseek", "Album (2001)")
    landing.mkdir(parents=True)
    newer_file = landing / "01 A.flac"
    newer_file.write_bytes(b"current owner's acquisition")
    async with SessionLocal() as session:
        assert (await session.get(Setting, "landing_claims_version")).value == "1"
        assert (await session.get(Job, ids[0])).landing_claim is None
        current = await session.get(Job, ids[1])
        assert current.landing_claim == str(landing)
        assert current.job_ref["transfers"] == ["peer1-transfer"]
    await jobs.cancel(await current_runtime(), ids[0])
    assert newer_file.read_bytes() == b"current owner's acquisition"
    assert deleted == []


@pytest.mark.parametrize(("states", "expected", "seen"), [
    ([], "queued", False),
    (["Completed, Succeeded", "Completed, Errored"], "failed", True),
    (["Completed, Succeeded", "Completed, Succeeded"], "complete", True),
    (["Completed, Succeeded", "InProgress"], "downloading", True),
])
async def test_slskd_status(soulseek, peer, states, expected, seen):
    eng, batches, _, _ = soulseek
    job_ref = await batch(eng, peer)
    batches[job_ref["batch"]] = [
        {"filename": file["filename"], "state": state, "size": 10, "bytesTransferred": 5}
        for file, state in zip(peer["files"], states)]
    status = await eng.status(job_ref)
    assert (status.state, status.seen) == (expected, seen)


@pytest.mark.parametrize("namespace", ["../etc", "/etc", "music/../../etc"])
async def test_slskd_refuses_a_batch_destination_outside_its_root(soulseek, peer, namespace):
    eng, _, posted, _ = soulseek
    with pytest.raises(EngineError, match="invalid batch namespace"):
        await eng.reference(peer, namespace, uuid.uuid4().hex)
    assert posted == []


@pytest.mark.parametrize("storage", ["/complete/../etc", "/complete", "/complete/x/../..", "complete/x"])
async def test_sabnzbd_refuses_a_finished_folder_outside_its_own(route, storage):
    def handler(request):
        mode = request.url.params.get("mode")
        if mode == "history":
            return httpx.Response(200, json={"history": {"slots": [
                {"nzo_id": "n1", "status": "Completed", "storage": storage}]}})
        return httpx.Response(200, json={"config": {"misc": {"complete_dir": "/complete"}}})
    route(handler)
    eng = engine(sabnzbd.SabnzbdEngine, "sabnzbd", "http://sab:8080",
                 f"{settings.landing_root}/usenet")
    with pytest.raises(EngineError, match="not inside"):
        await eng.completed_path({"nzo_id": "n1"})


async def test_a_finished_path_is_given_normalised(route):
    route(lambda r: httpx.Response(200, json={"history": {"slots": [
        {"nzo_id": "n1", "status": "Completed", "storage": "/complete//music/./x/"}]}})
        if r.url.params.get("mode") == "history"
        else httpx.Response(200, json={"config": {"misc": {"complete_dir": "/complete/"}}}))
    eng = engine(sabnzbd.SabnzbdEngine, "sabnzbd", "http://sab:8080",
                 f"{settings.landing_root}/usenet")
    assert await eng.completed_path({"nzo_id": "n1"}) == f"{settings.landing_root}/usenet/music/x"


async def test_an_engine_landing_outside_the_landing_zone_is_refused(route):
    eng = engine(slskd.SlskdEngine, "slskd", "http://slskd:5030", "/etc")
    route(lambda r: httpx.Response(200, json={"directories": {"downloads": "/downloads"}}))
    with pytest.raises(EngineError, match="outside the landing zone"):
        await eng.reference({"username": "peer", "files": []}, "music", uuid.uuid4().hex)


@pytest.mark.parametrize(("torrent", "expected"), [
    ({"state": "moving", "progress": 1.0}, "downloading"),
    ({"state": "checkingUP", "progress": 1.0}, "downloading"),
    ({"state": "stalledUP", "progress": 1.0}, "complete"),
    ({"state": "stoppedUP", "progress": 1.0}, "complete"),
    ({"state": "error", "progress": 0.3}, "failed"),
    ({"state": "missingFiles", "progress": 1.0}, "failed"),
])
async def test_qbittorrent_status(route, torrent, expected):
    def handler(request):
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(204)
        if request.url.path == "/api/v2/torrents/files":
            return httpx.Response(200, json=[{"name": "x", "size": 1}])
        return httpx.Response(200, json=[{**torrent, "name": "x", "eta": 8640000}])
    route(handler)
    eng = engine(qbittorrent.QbittorrentEngine, "qbittorrent", "http://qbt:8090",
                 f"{settings.landing_root}/torrent")
    status = await eng.status({"hash": "h"})
    assert status.state == expected
    assert status.eta_seconds is None


async def test_qbittorrent_holding_no_such_torrent_has_not_seen_it(route):
    route(lambda r: httpx.Response(204) if r.url.path.endswith("/login")
          else httpx.Response(200, json=[]))
    eng = engine(qbittorrent.QbittorrentEngine, "qbittorrent", "http://qbt:8090",
                 f"{settings.landing_root}/torrent")
    assert (await eng.status({"hash": "h"})).seen is False


@pytest.mark.parametrize("body", [b"<html>login</html>", b"d4:infoi1e", b"i5e", b"d3:foo"])
async def test_what_is_not_a_torrent_is_refused_without_naming_the_indexer(route, body):
    def handler(request):
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(204)
        if request.url.host == "indexer":
            return httpx.Response(200, content=body)
        if request.url.path == "/api/v2/app/preferences":
            return httpx.Response(200, json={"save_path": "/downloads"})
        return httpx.Response(200)
    route(handler)
    eng = engine(qbittorrent.QbittorrentEngine, "qbittorrent", "http://qbt:8090",
                 f"{settings.landing_root}/torrent")
    with pytest.raises(EngineError, match="not a torrent") as refused:
        await eng.grab({"engine": "qbittorrent", "title": "t",
                        "torrent_url": "http://indexer/dl?apikey=hunter2"}, "music")
    assert "hunter2" not in str(refused.value) and "indexer/dl" not in str(refused.value)



def qbt_adding(route, indexer):
    added = []

    def handler(request):
        if request.url.host == "prowlarr":
            return indexer(request)
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(204)
        if request.url.path == "/api/v2/app/preferences":
            return httpx.Response(200, json={"save_path": "/downloads"})
        if request.url.path == "/api/v2/torrents/add":
            added.append(request)
            return httpx.Response(200, text="Ok.")
        return httpx.Response(200)
    route(handler)
    return engine(qbittorrent.QbittorrentEngine, "qbittorrent", "http://qbt:8090",
                  f"{settings.landing_root}/torrent"), added


async def test_a_prowlarr_link_that_redirects_to_a_magnet_adds_that_magnet(route):
    magnet = "magnet:?xt=urn:btih:113F96A92162FB8FCFE51A8FAFB8B76CEF483CFB&dn=x"
    eng, added = qbt_adding(route, lambda r: httpx.Response(301, headers={"location": magnet}))
    job = await eng.grab({"engine": "qbittorrent", "title": "t",
                          "magnet": "http://prowlarr/8/download?apikey=k&link=abc",
                          "torrent_url": "http://indexer/dl"}, "video")
    assert job["hash"] == "113f96a92162fb8fcfe51a8fafb8b76cef483cfb"
    assert dict(parse_qsl(added[0].content.decode()))["urls"] == magnet


async def test_a_prowlarr_link_that_serves_the_torrent_adds_the_file(route):
    torrent = qbittorrent._bencode({b"info": {b"name": b"x", b"length": 1}})
    eng, added = qbt_adding(route, lambda r: httpx.Response(200, content=torrent))
    job = await eng.grab({"engine": "qbittorrent", "title": "t",
                          "magnet": "http://prowlarr/9/download?link=abc"}, "video")
    assert job["hash"] == hashlib.sha1(qbittorrent._bencode({b"name": b"x", b"length": 1})).hexdigest()
    assert b"application/x-bittorrent" in added[0].content


def qbt_reading(route, served):
    def handler(request):
        if request.url.host in ("prowlarr", "indexer"):
            return served(request)
        raise AssertionError(f"inspect asked qBittorrent itself: {request.url}")
    route(handler)
    return engine(qbittorrent.QbittorrentEngine, "qbittorrent", "http://qbt:8090",
                  f"{settings.landing_root}/torrent")


def bencoded(info):
    return qbittorrent._bencode({b"announce": b"http://tracker/a", b"info": info})


async def test_a_single_file_torrent_declares_that_file(route):
    torrent = bencoded({b"name": b"Film.2001.mkv", b"length": 4_700_000_000,
                        b"piece length": 1, b"pieces": b""})
    eng = qbt_reading(route, lambda r: httpx.Response(200, content=torrent))
    contents = await eng.inspect({"engine": "qbittorrent",
                                  "magnet": "http://prowlarr/9/download?link=abc"})
    assert contents.available
    assert [(f.name, f.size) for f in contents.files] == [("Film.2001.mkv", 4_700_000_000)]


async def test_a_folder_torrent_declares_its_files_under_the_folder_without_padding(route):
    torrent = bencoded({b"name": b"Album (2001)", b"files": [
        {b"length": 31_000_000, b"path": [b"CD1", b"01 A.flac"]},
        {b"length": 1_000, b"path": [b".pad", b"1000"], b"attr": b"p"},
        {b"length": 400_000, b"path": [b"cover.jpg"],
         b"path.utf-8": ["cover.jpg".encode()]},
        {b"length": 7, b"path": [b"x"], b"path.utf-8": ["Čćž.txt".encode()]},
    ]})
    eng = qbt_reading(route, lambda r: httpx.Response(200, content=torrent))
    contents = await eng.inspect({"engine": "qbittorrent", "torrent_url": "http://indexer/dl/1"})
    assert [(f.name, f.size) for f in contents.files] == [
        ("Album (2001)/CD1/01 A.flac", 31_000_000), ("Album (2001)/cover.jpg", 400_000),
        ("Album (2001)/Čćž.txt", 7)]


async def test_a_v2_torrent_declares_the_files_of_its_tree(route):
    torrent = bencoded({b"name": b"Show.S01", b"meta version": 2, b"file tree": {
        b"E01.mkv": {b"": {b"length": 900, b"pieces root": b"r"}},
        b"Subs": {b"E01.srt": {b"": {b"length": 30}}},
    }})
    eng = qbt_reading(route, lambda r: httpx.Response(200, content=torrent))
    contents = await eng.inspect({"engine": "qbittorrent", "torrent_url": "http://indexer/dl/2"})
    assert sorted((f.name, f.size) for f in contents.files) == [
        ("Show.S01/E01.mkv", 900), ("Show.S01/Subs/E01.srt", 30)]


@pytest.mark.parametrize("ref", [
    {"magnet": "magnet:?xt=urn:btih:113F96A92162FB8FCFE51A8FAFB8B76CEF483CFB"},
    {"magnet": "http://prowlarr/8/download?link=abc"},
])
async def test_a_magnet_cannot_be_looked_inside_and_says_why(route, ref):
    eng = qbt_reading(route, lambda r: httpx.Response(
        301, headers={"location": "magnet:?xt=urn:btih:113F96A92162FB8FCFE51A8FAFB8B76CEF483CFB"}))
    contents = await eng.inspect({"engine": "qbittorrent", **ref})
    assert not contents.available and contents.files == []
    assert "metadata" in contents.detail


async def test_what_is_not_a_torrent_cannot_be_looked_inside_and_keeps_the_key(route):
    eng = qbt_reading(route, lambda r: httpx.Response(200, content=b"<html>login</html>"))
    contents = await eng.inspect({"engine": "qbittorrent",
                                  "torrent_url": "http://indexer/dl?apikey=hunter2"})
    assert not contents.available and "not a torrent" in contents.detail
    assert "hunter2" not in contents.detail


async def test_an_indexer_that_fails_cannot_be_looked_inside_and_keeps_the_key(route):
    eng = qbt_reading(route, lambda r: httpx.Response(500))
    contents = await eng.inspect({"engine": "qbittorrent",
                                  "torrent_url": "http://indexer/dl?apikey=hunter2"})
    assert not contents.available and "could not be read" in contents.detail
    assert "hunter2" not in contents.detail


async def test_qbittorrent_status_lists_the_files_once_it_has_the_metadata(route):
    asked = []

    def handler(request):
        asked.append(request.url.path)
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(204)
        if request.url.path == "/api/v2/torrents/files":
            assert request.url.params["hash"] == "h"
            return httpx.Response(200, json=[
                {"index": 0, "name": "Album/01 A.flac", "size": 31_000_000, "priority": 1},
                {"index": 1, "name": "Album/01 A.mp3.exe", "size": 2_000, "priority": 1}])
        return httpx.Response(200, json=[{"state": "downloading", "progress": 0.1,
                                          "name": "Album", "eta": 60}])
    route(handler)
    eng = engine(qbittorrent.QbittorrentEngine, "qbittorrent", "http://qbt:8090",
                 f"{settings.landing_root}/torrent")
    status = await eng.status({"hash": "h"})
    assert [(f.name, f.size) for f in status.files] == [
        ("Album/01 A.flac", 31_000_000), ("Album/01 A.mp3.exe", 2_000)]


async def test_a_magnet_still_fetching_its_metadata_lists_no_files(route):
    asked = []

    def handler(request):
        asked.append(request.url.path)
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(204)
        return httpx.Response(200, json=[{"state": "metaDL", "progress": 0, "name": "h"}])
    route(handler)
    eng = engine(qbittorrent.QbittorrentEngine, "qbittorrent", "http://qbt:8090",
                 f"{settings.landing_root}/torrent")
    status = await eng.status({"hash": "h"})
    assert status.state == "downloading" and status.files == []
    assert "/api/v2/torrents/files" not in asked


def test_a_base32_magnet_names_the_same_infohash():
    hex_id = "113f96a92162fb8fcfe51a8fafb8b76cef483cfb"
    b32 = base64.b32encode(bytes.fromhex(hex_id)).decode()
    assert qbittorrent._magnet_hash(f"magnet:?xt=urn:btih:{b32}&dn=x") == hex_id


def sab(route, queue=(), history=()):
    def handler(request):
        mode = request.url.params.get("mode")
        if mode == "queue":
            return httpx.Response(200, json={"queue": {"slots": list(queue), "kbpersec": "100"}})
        if mode == "history":
            return httpx.Response(200, json={"history": {"slots": list(history)}})
        return httpx.Response(404)
    route(handler)
    return engine(sabnzbd.SabnzbdEngine, "sabnzbd", "http://sab:8080",
                  f"{settings.landing_root}/usenet")


async def test_sabnzbd_in_the_queue_is_downloading(route):
    eng = sab(route, queue=[{"nzo_id": "n1", "percentage": "40", "timeleft": "0:01:05",
                             "status": "Downloading", "mbleft": "6", "mb": "10"}])
    status = await eng.status({"nzo_id": "n1"})
    assert (status.state, status.progress, status.eta_seconds, status.speed_bps) == (
        "downloading", 0.4, 65, 102400)


@pytest.mark.parametrize(("slot", "expected"), [
    ({"status": "Completed", "storage": "/complete/music/x"}, "complete"),
    ({"status": "Failed", "fail_message": "out of retention"}, "failed"),
    ({"status": "Extracting"}, "downloading"),
])
async def test_sabnzbd_in_the_history(route, slot, expected):
    eng = sab(route, history=[{"nzo_id": "n1", **slot}])
    status = await eng.status({"nzo_id": "n1"})
    assert status.state == expected


async def test_sabnzbd_holding_the_job_nowhere_has_not_seen_it(route):
    assert (await sab(route).status({"nzo_id": "n1"})).seen is False


async def test_an_engine_that_answers_with_a_page_is_an_engine_error(route):
    route(lambda r: httpx.Response(200, text="<html>SABnzbd login</html>"))
    eng = engine(sabnzbd.SabnzbdEngine, "sabnzbd", "http://sab:8080",
                 f"{settings.landing_root}/usenet")
    with pytest.raises(EngineError, match="not JSON"):
        await eng.probe()


TUNNEL = "http://opus_vpn_prowlarr:8888"
SEARCHER = "http://opus_vpn_prowlarr:9696/prowlarr"
NZB = (b'<?xml version="1.0"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">'
       b'<file subject="&quot;a.flac&quot; yEnc (1/1)"/></nzb>')


@pytest.fixture
def wire(monkeypatch):
    """`route`, with the handler told which way out each request took."""
    real = httpx.AsyncClient

    def install(handler):
        def client(*args, **kwargs):
            proxy = kwargs.pop("proxy", None)
            kwargs["transport"] = httpx.MockTransport(lambda request: handler(request, proxy))
            return real(*args, **kwargs)
        monkeypatch.setattr(httpx, "AsyncClient", client)
    return install


def tunnelled(kind, name, url, proxy=TUNNEL):
    return kind(SPEC_BY_NAME[name], EngineConfig(
        name=name, mode="bundled", enabled_flag=True, url=url,
        landing_dir=settings.landing_root, indexer_proxy=proxy), Creds())


def searcher_redirecting_to(location, body):
    def answer(request):
        if request.url.host == "opus_vpn_prowlarr":
            return httpx.Response(301, headers={"location": location})
        return httpx.Response(200, content=body)
    return answer


async def test_the_hop_to_the_indexer_leaves_through_the_searchers_tunnel(wire):
    torrent = qbittorrent._bencode({b"info": {b"name": b"x", b"length": 1}})
    indexer = searcher_redirecting_to("https://indexer.example/dl/1.torrent", torrent)
    seen = []

    def handler(request, proxy):
        seen.append((request.url.host, proxy))
        if request.url.host != "qbt":
            return indexer(request)
        if request.url.path == "/api/v2/app/preferences":
            return httpx.Response(200, json={"save_path": "/downloads"})
        return httpx.Response(200, text="Ok.")
    wire(handler)
    eng = tunnelled(qbittorrent.QbittorrentEngine, "qbittorrent", "http://qbt:8090")
    await eng.grab({"engine": "qbittorrent", "title": "t",
                    "torrent_url": f"{SEARCHER}/3/download?link=a"}, "video")
    assert ("opus_vpn_prowlarr", None) in seen
    assert ("indexer.example", TUNNEL) in seen
    assert {proxy for host, proxy in seen if host == "qbt"} == {None}


async def test_without_a_tunnel_the_indexer_is_reached_directly(wire):
    seen = []

    def handler(request, proxy):
        seen.append(proxy)
        return searcher_redirecting_to("https://usenet.example/get", NZB)(request)
    wire(handler)
    eng = tunnelled(sabnzbd.SabnzbdEngine, "sabnzbd", "http://sab:8080", proxy="")
    contents = await eng.inspect({"nzb_url": f"{SEARCHER}/4/download?link=b"})
    assert contents.available and set(seen) == {None}


def sab_taking_files(wire, indexer):
    seen, added = [], []

    def handler(request, proxy):
        seen.append((request.url.host, proxy))
        if request.url.host != "sab":
            return indexer(request)
        mode = request.url.params.get("mode")
        if mode == "get_config":
            return httpx.Response(200, json={"config": {"categories": [
                {"name": "music", "dir": "music"}]}})
        if mode == "addfile":
            added.append(request)
            return httpx.Response(200, json={"status": True, "nzo_ids": ["n1"]})
        return httpx.Response(400)
    wire(handler)
    return tunnelled(sabnzbd.SabnzbdEngine, "sabnzbd", "http://sab:8080"), seen, added


async def test_sabnzbd_is_handed_the_nzb_the_tunnel_fetched(wire):
    eng, seen, added = sab_taking_files(
        wire, searcher_redirecting_to("https://usenet.example/api?t=get&apikey=hunter2", NZB))
    job = await eng.grab({"engine": "sabnzbd", "title": "Album",
                          "nzb_url": f"{SEARCHER}/4/download?link=b"}, "music")
    assert job["nzo_id"] == "n1"
    assert ("usenet.example", TUNNEL) in seen
    assert added[0].method == "POST" and NZB in added[0].content
    assert added[0].url.params["nzbname"] == "Album"


async def test_an_nzb_the_tunnel_cannot_fetch_fails_the_grab_without_its_key(wire):
    eng, _, added = sab_taking_files(wire, lambda request: httpx.Response(
        502 if request.url.host == "usenet.example"
        else 301, headers={"location": "https://usenet.example/api?t=get&apikey=hunter2"}))
    with pytest.raises(ReleaseUnreachable, match="could not be read") as refused:
        await eng.grab({"engine": "sabnzbd", "title": "Album",
                        "nzb_url": f"{SEARCHER}/4/download?link=b&apikey=hunter2"}, "music")
    assert "hunter2" not in str(refused.value)
    assert not added


async def test_a_connection_the_tunnel_garbles_is_tried_again(wire, monkeypatch):
    monkeypatch.setattr(release_link, "_CONNECT_PAUSES", (0, 0))
    tries = []

    def indexer(request):
        if request.url.host == "usenet.example":
            tries.append(request)
            if len(tries) < 3:
                raise httpx.ConnectError("[SSL: WRONG_VERSION_NUMBER] wrong version number")
        return searcher_redirecting_to("https://usenet.example/api?t=get", NZB)(request)
    eng, _, added = sab_taking_files(wire, indexer)
    await eng.grab({"engine": "sabnzbd", "title": "Album",
                    "nzb_url": f"{SEARCHER}/4/download?link=b"}, "music")
    assert len(tries) == 3 and NZB in added[0].content


async def test_a_connection_that_never_opens_fails_the_release_after_three_tries(wire, monkeypatch):
    monkeypatch.setattr(release_link, "_CONNECT_PAUSES", (0, 0))
    tries = []

    def indexer(request):
        if request.url.host == "usenet.example":
            tries.append(request)
            raise httpx.ConnectError("[SSL: WRONG_VERSION_NUMBER] wrong version number")
        return searcher_redirecting_to("https://usenet.example/api?t=get", NZB)(request)
    eng, _, added = sab_taking_files(wire, indexer)
    with pytest.raises(ReleaseUnreachable, match="WRONG_VERSION_NUMBER"):
        await eng.grab({"engine": "sabnzbd", "title": "Album",
                        "nzb_url": f"{SEARCHER}/4/download?link=b"}, "music")
    assert len(tries) == 3 and not added


async def test_a_torrent_the_indexer_will_not_serve_fails_the_release(route):
    eng, added = qbt_adding(route, lambda r: httpx.Response(500))
    with pytest.raises(ReleaseUnreachable, match="could not be read"):
        await eng.grab({"engine": "qbittorrent", "title": "t",
                        "torrent_url": "http://prowlarr/9/download?apikey=hunter2"}, "video")
    assert not added


def qbt_connected(route, transfer, dht=True):
    def handler(request):
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(204)
        if request.url.path == "/api/v2/transfer/info":
            return httpx.Response(200, json=transfer)
        if request.url.path == "/api/v2/app/preferences":
            return httpx.Response(200, json={"dht": dht})
        if request.url.path == "/api/v2/app/version":
            return httpx.Response(200, text="v5.3.1")
        return httpx.Response(404)
    route(handler)
    return engine(qbittorrent.QbittorrentEngine, "qbittorrent", "http://qbt:8090",
                  f"{settings.landing_root}/torrent")


@pytest.mark.parametrize("transfer, dht, cut", [
    ({"connection_status": "firewalled", "dht_nodes": 0}, True, "no DHT node (firewalled)"),
    ({"connection_status": "disconnected", "dht_nodes": 0}, True, "no connection"),
    ({"connection_status": "firewalled", "dht_nodes": 107}, True, None),
    ({"connection_status": "connected", "dht_nodes": 0}, False, None),
])
async def test_qbittorrent_that_reaches_no_peer_is_cut_off(route, transfer, dht, cut):
    eng = qbt_connected(route, transfer, dht)
    reason = await eng.cut_off()
    assert (reason is None) if cut is None else (cut in reason)
    health = await eng.health()
    assert health.ok is (cut is None)


class Stuck:
    def __init__(self, name="qbittorrent", mode="bundled"):
        self.name, self.spec, self.enabled = name, SPEC_BY_NAME[name], True
        self.mode = EngineMode(mode)
        self.reason = "qBittorrent reaches no DHT node (firewalled)"

    async def cut_off(self):
        return self.reason


@pytest.fixture
def watched(monkeypatch):
    clock, restarts, stuck = [0.0], [], Stuck()

    async def runtime():
        return None

    async def restart(spec):
        restarts.append(spec.name)
    monkeypatch.setattr(watch, "current_runtime", runtime)
    monkeypatch.setattr(watch, "build_engines", lambda runtime: [stuck, Stuck("sabnzbd", "external")])
    monkeypatch.setattr(watch.provision, "restart", restart)
    monkeypatch.setattr(watch.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(watch, "_cut_since", {})
    monkeypatch.setattr(watch, "_restarted", set())
    monkeypatch.setattr(watch, "_given_up", set())
    return clock, restarts, stuck


async def test_an_engine_cut_off_past_the_grace_is_restarted_once(watched, caplog):
    clock, restarts, stuck = watched
    await watch.sweep()
    clock[0] = watch._GRACE_SECONDS - 1
    await watch.sweep()
    assert restarts == []
    clock[0] = watch._GRACE_SECONDS
    await watch.sweep()
    assert restarts == ["qbittorrent"]
    clock[0] += watch._GRACE_SECONDS
    await watch.sweep()
    clock[0] += watch._GRACE_SECONDS
    await watch.sweep()
    assert restarts == ["qbittorrent"]
    assert sum("still cut off" in r.message for r in caplog.records) == 1


async def test_an_engine_that_comes_back_is_watched_afresh(watched):
    clock, restarts, stuck = watched
    await watch.sweep()
    clock[0] = watch._GRACE_SECONDS
    await watch.sweep()
    stuck.reason = None
    await watch.sweep()
    stuck.reason = "qBittorrent has no connection"
    clock[0] += 1
    await watch.sweep()
    clock[0] += watch._GRACE_SECONDS
    await watch.sweep()
    assert restarts == ["qbittorrent", "qbittorrent"]


SEGMENTED = (b'<?xml version="1.0"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">'
             b'<file subject="&quot;a.mkv&quot; yEnc (1/2)"><segments>'
             b'<segment bytes="10" number="1">one@post</segment>'
             b'<segment bytes="10" number="2">two@post</segment>'
             b'</segments></file></nzb>')


class Account(Creds):
    def get(self, engine, key):
        return {"usenet_host": "news.example", "usenet_port": "563", "usenet_ssl": "true",
                "usenet_username": "u", "usenet_password": "pw"}.get(key, "k")


def with_account():
    return sabnzbd.SabnzbdEngine(SPEC_BY_NAME["sabnzbd"], EngineConfig(
        name="sabnzbd", mode="bundled", enabled_flag=True, url="http://sab:8080",
        landing_dir=settings.landing_root, indexer_proxy=TUNNEL), Account())


async def test_a_post_the_provider_no_longer_holds_is_told_by_its_articles(wire, monkeypatch):
    asked = []

    async def absent(host, port, use_ssl, username, password, ids):
        asked.append((host, ids))
        return 1
    monkeypatch.setattr(sabnzbd.nntp, "absent", absent)
    wire(lambda request, proxy: searcher_redirecting_to("https://usenet.example/get", SEGMENTED)(request))
    eng = with_account()
    contents = await eng.inspect({"nzb_url": f"{SEARCHER}/4/download?link=b"})
    assert asked == [("news.example", ["one@post", "two@post"])]
    assert (contents.articles_sampled, contents.articles_absent) == (2, 1)
    assert contents.available and "1 of 2 sampled articles gone" in contents.detail


async def test_a_provider_that_cannot_be_asked_leaves_the_post_unjudged(wire, monkeypatch):
    async def absent(*args):
        raise ConnectionRefusedError("refused")
    monkeypatch.setattr(sabnzbd.nntp, "absent", absent)
    wire(lambda request, proxy: searcher_redirecting_to("https://usenet.example/get", SEGMENTED)(request))
    eng = with_account()
    contents = await eng.inspect({"nzb_url": f"{SEARCHER}/4/download?link=b"})
    assert (contents.articles_sampled, contents.articles_absent) == (0, 0)
    assert contents.available and "articles not checked" in contents.detail


async def test_a_post_read_once_is_not_fetched_again_but_its_articles_are_asked_again(wire, monkeypatch):
    fetched, asked = [], []

    async def absent(host, port, use_ssl, username, password, ids):
        asked.append(ids)
        return 0
    monkeypatch.setattr(sabnzbd.nntp, "absent", absent)

    def handler(request, proxy):
        fetched.append(str(request.url))
        return searcher_redirecting_to("https://usenet.example/get", SEGMENTED)(request)
    wire(handler)
    eng = with_account()
    for _ in range(2):
        contents = await eng.inspect({"nzb_url": f"{SEARCHER}/4/download?link=b"})
        assert contents.available and contents.articles_sampled == 2
    assert len([u for u in fetched if "usenet.example" in u]) == 1
    assert len(asked) == 2


@pytest.mark.parametrize(("raised", "said"), [
    (httpx.ReadTimeout(""), "prowlarr: ReadTimeout after 15 s"),
    (httpx.ConnectError(""), "prowlarr: ConnectError"),
    (httpx.ConnectError("[Errno 111] Connection refused"), "prowlarr: [Errno 111] Connection refused"),
])
async def test_a_failure_that_carries_no_text_still_says_what_it_was(route, raised, said):
    def handler(request):
        raise raised
    route(handler)
    with pytest.raises(EngineError) as refused:
        await engine(prowlarr.ProwlarrEngine, "prowlarr", "http://prowlarr", "/landing").probe()
    assert str(refused.value) == said
