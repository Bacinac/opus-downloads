import asyncio
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from opus.engines import prowlarr
from opus.engines.base import EngineConfig, EngineError, LeftOut
from opus.engines.catalog import SPEC_BY_NAME

INDEXERS = [
    {"id": 9, "name": "EZTV", "enable": True},
    {"id": 7, "name": "NZBgeek", "enable": True},
    {"id": 8, "name": "Knaben", "enable": True},
    {"id": 5, "name": "IPTorrents", "enable": False},
]


def release(indexer):
    return {"title": f"Show S01E02 {indexer}", "protocol": "usenet", "indexer": indexer,
            "downloadUrl": f"http://prowlarr/{indexer}/download", "guid": indexer}


class Creds:
    def get(self, engine, key):
        return "k"

    def has(self, engine, key):
        return True


class Prowlarr:
    """Prowlarr answering a search per indexer: what each indexer does, and its
    status as Prowlarr keeps it."""

    def __init__(self, monkeypatch, answers, status=()):
        self.answers = answers
        self.status = list(status)
        self.asked = []
        real = httpx.AsyncClient

        def client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(self.handle)
            return real(*args, **kwargs)
        monkeypatch.setattr(httpx, "AsyncClient", client)

    async def handle(self, request):
        path = request.url.path
        if path.endswith("/api/v1/indexer"):
            return httpx.Response(200, json=INDEXERS)
        if path.endswith("/api/v1/indexerstatus"):
            return httpx.Response(200, json=self.status)
        indexer = int(request.url.params["indexerIds"])
        self.asked.append(indexer)
        answer = self.answers[indexer]
        if isinstance(answer, float):
            await asyncio.sleep(answer)
            raise httpx.ReadTimeout("", request=request)
        if answer == "fails":
            self.status.append({"indexerId": indexer,
                                "mostRecentFailure": datetime.now(UTC).isoformat()})
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=answer)


def engine():
    return prowlarr.ProwlarrEngine(SPEC_BY_NAME["prowlarr"], EngineConfig(
        name="prowlarr", mode="external", enabled_flag=True, url="http://prowlarr"), Creds())


async def test_a_slow_indexer_loses_only_its_own_releases(monkeypatch, caplog):
    fake = Prowlarr(monkeypatch, {9: 0.2, 7: [release("NZBgeek")], 8: "fails"})
    searcher = engine()
    with caplog.at_level(logging.WARNING, logger="opus.engines.prowlarr"):
        found = await searcher.search("Show S01E02", "tv")
    assert [r.indexer for r in found] == ["NZBgeek"]
    assert searcher.left_out == (LeftOut("EZTV", "ReadTimeout after 60 s"),
                                 LeftOut("Knaben", "failed in Prowlarr"))
    assert sorted(fake.asked) == [7, 8, 9]
    assert [r.getMessage() for r in caplog.records] == [
        "prowlarr: EZTV left out of the search 'Show S01E02': ReadTimeout after 60 s",
        "prowlarr: Knaben left out of the search 'Show S01E02': failed in Prowlarr"]


async def test_the_indexers_are_asked_side_by_side(monkeypatch):
    Prowlarr(monkeypatch, {9: 0.3, 7: 0.3, 8: [release("Knaben")]})
    started = asyncio.get_running_loop().time()
    await engine().search("x", "tv")
    assert asyncio.get_running_loop().time() - started < 0.5


async def test_an_indexer_that_found_nothing_has_answered(monkeypatch):
    searcher = engine()
    Prowlarr(monkeypatch, {9: [], 7: [release("NZBgeek")], 8: []},
             status=[{"indexerId": 8, "mostRecentFailure": "2026-01-01T00:00:00Z"}])
    assert len(await searcher.search("x", "tv")) == 1
    assert searcher.left_out == ()


async def test_an_indexer_prowlarr_rests_is_not_asked_and_is_named(monkeypatch):
    until = (datetime.now(UTC) + timedelta(minutes=15)).isoformat().replace("+00:00", "Z")
    fake = Prowlarr(monkeypatch, {7: [release("NZBgeek")], 8: []},
                    status=[{"indexerId": 9, "disabledTill": until}])
    searcher = engine()
    await searcher.search("x", "tv")
    assert sorted(fake.asked) == [7, 8]
    assert searcher.left_out == (LeftOut("EZTV", "disabled by Prowlarr after failures"),)


async def test_the_search_fails_only_when_no_indexer_answered(monkeypatch):
    Prowlarr(monkeypatch, {9: 0.01, 7: "fails", 8: 0.01})
    with pytest.raises(EngineError) as failed:
        await engine().search("x", "tv")
    assert str(failed.value) == ("prowlarr: no indexer answered: EZTV: ReadTimeout after 60 s; "
                                 "Knaben: ReadTimeout after 60 s; NZBgeek: failed in Prowlarr")
