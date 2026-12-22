"""Prowlarr — indexer aggregator. It searches every configured indexer and
returns usenet + torrent releases; it never grabs. Each release it yields
carries the grab_ref of the engine that *can* grab it — SABnzbd for usenet,
qBittorrent for torrent — which is what lets /grab stay protocol-agnostic.
Swappable: adopt an existing instance (external) or run a managed one
(bundled)."""

import asyncio
import logging
from datetime import UTC, datetime

from opus.engines.base import EngineError, EngineHealth, LeftOut, Protocol, Release, Searcher
from opus.engines.service import ServiceEngine

log = logging.getLogger(__name__)

# Newznab/Torznab category roots. "any" searches all three at once rather than
# dropping the filter — an unfiltered indexer query also returns software, books
# and XXX, which no consumer of OPUS has asked for.
CATEGORIES = {
    "movie": (2000,),
    "tv": (5000,),
    "music": (3000,),
    "any": (2000, 5000, 3000),
}

SEARCH_TIMEOUT = 60
# the indexer list and status are Prowlarr's own; with them a search stays
# inside the 90 s Library gives it
STATUS_TIMEOUT = 5


class ProwlarrEngine(ServiceEngine, Searcher):
    def auth_headers(self) -> dict[str, str]:
        return {"X-Api-Key": self.secret("api_key")}

    async def probe(self) -> EngineHealth:
        async with self.http(15) as client:
            resp = await client.get("/api/v1/health")
            resp.raise_for_status()
            # Prowlarr's health endpoint lists active warnings; an empty list is
            # a clean instance, entries are the instance's own complaints
            issues = resp.json()
        if issues:
            first = issues[0].get("message", "")
            return EngineHealth(True, f"reachable, {len(issues)} indexer warning(s): {first}")
        return EngineHealth(True, "reachable")

    async def search(self, query: str, type: str) -> list[Release]:
        """Each enabled indexer is asked on its own, side by side, because
        Prowlarr answers a search of several only when the slowest of them has:
        one indexer stuck behind a challenge it cannot pass would otherwise take
        every other indexer's releases down with it. An indexer that fails loses
        only its own; the search fails only when none answered."""
        started = datetime.now(UTC)
        indexers, self.left_out = await self._indexers(started)
        if not indexers:
            if self.left_out:
                raise EngineError(f"{self.name}: every indexer is disabled: "
                                  + "; ".join(f"{m.source}: {m.detail}" for m in self.left_out))
            raise EngineError(f"{self.name}: no indexer is enabled")
        params = {"query": query, "type": "search",
                  "categories": list(CATEGORIES.get(type, CATEGORIES["any"]))}
        answers = await asyncio.gather(
            *(self._search_one(id, params) for id in indexers), return_exceptions=True)
        failures = []
        found: list[dict] = []
        silent = []
        for (id, name), answer in zip(indexers.items(), answers):
            if isinstance(answer, asyncio.CancelledError):
                raise answer
            if isinstance(answer, BaseException):
                failures.append(LeftOut(name, str(answer).removeprefix(f"{self.name}: ")))
            elif answer:
                found.extend(answer)
            else:
                silent.append(id)
        # Prowlarr answers for an indexer that failed as for one that found
        # nothing; only its status tells the two apart
        if silent:
            failed = await self._failed_since(started)
            failures.extend(LeftOut(indexers[id], "failed in Prowlarr") for id in silent if id in failed)
        self.left_out += tuple(failures)
        for missed in self.left_out:
            log.warning("%s: %s left out of the search %r: %s", self.name, missed.source, query, missed.detail)
        if len(failures) == len(indexers):
            raise EngineError(f"{self.name}: no indexer answered: "
                              + "; ".join(f"{m.source}: {m.detail}" for m in self.left_out))
        return [r for r in (self._to_release(item) for item in found) if r]

    async def _indexers(self, now: datetime) -> tuple[dict[int, str], tuple[LeftOut, ...]]:
        """The indexers Prowlarr has enabled, by id, and those of them it has
        disabled for a while after failures, which it would skip itself."""
        async with self.http(STATUS_TIMEOUT) as client:
            listed = await client.get("/api/v1/indexer")
            listed.raise_for_status()
            status = await client.get("/api/v1/indexerstatus")
            status.raise_for_status()
            enabled = {i["id"]: i["name"] for i in listed.json() if i.get("enable")}
            resting = {s["indexerId"] for s in status.json()
                       if (until := _instant(s.get("disabledTill"))) and until > now}
        return ({id: name for id, name in enabled.items() if id not in resting},
                tuple(LeftOut(name, "disabled by Prowlarr after failures")
                      for id, name in enabled.items() if id in resting))

    async def _search_one(self, indexer: int, params: dict) -> list[dict]:
        async with self.http(SEARCH_TIMEOUT) as client:
            resp = await client.get("/api/v1/search", params={**params, "indexerIds": indexer})
            resp.raise_for_status()
            return resp.json()

    async def _failed_since(self, started: datetime) -> set[int]:
        async with self.http(STATUS_TIMEOUT) as client:
            status = await client.get("/api/v1/indexerstatus")
            status.raise_for_status()
            return {s["indexerId"] for s in status.json()
                    if (failed := _instant(s.get("mostRecentFailure"))) and failed >= started}

    def _to_release(self, item: dict) -> Release | None:
        title = item.get("title", "")
        protocol = item.get("protocol")
        indexer = item.get("indexer", "")
        size = item.get("size") or None
        age = item.get("age")
        categories = [c["id"] for c in item.get("categories") or [] if c.get("id")]
        if protocol == "usenet":
            url = item.get("downloadUrl") or item.get("guid")
            if not url:
                return None
            return Release(
                title=title, protocol=Protocol.USENET, source="sabnzbd",
                grab_ref={"engine": "sabnzbd", "nzb_url": url, "title": title},
                size=size, age_days=age, indexer=indexer, categories=categories,
                guid=item.get("guid") or "",
            )
        if protocol == "torrent":
            magnet = item.get("magnetUrl")
            url = item.get("downloadUrl") or item.get("guid")
            if not magnet and not url:
                return None
            return Release(
                title=title, protocol=Protocol.TORRENT, source="qbittorrent",
                grab_ref={"engine": "qbittorrent", "magnet": magnet,
                          "torrent_url": url, "title": title},
                size=size, seeders=item.get("seeders"), age_days=age, indexer=indexer,
                categories=categories, guid=item.get("guid") or "",
            )
        return None


def _instant(said: str | None) -> datetime | None:
    if not said:
        return None
    moment = datetime.fromisoformat(said.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)
