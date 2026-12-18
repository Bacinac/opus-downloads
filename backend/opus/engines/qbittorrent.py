"""qBittorrent — torrent grab/track. It searches nothing (Prowlarr feeds it
releases); it adds a magnet or a .torrent and tracks the download by infohash.
Swappable: external adopts the existing instance, bundled runs one behind a VPN
netns.

The namespace becomes a qBittorrent category whose save path is a namespace
subfolder of qBittorrent's own download root, which is what keeps each consuming
app's downloads in their own subtree of the landing zone. OPUS reads that root
from the running instance rather than assuming it, so the landing mapping holds
whatever the instance is configured with."""

import asyncio
import base64
import hashlib
import re
from urllib.parse import parse_qs, urlparse

import httpx

from opus.engines import release_link
from opus.engines.base import (
    ContentFile,
    Contents,
    EngineError,
    EngineHealth,
    Grabber,
    JobStatus,
    ReleaseUnreachable,
    unseen,
)
from opus.engines.service import ServiceEngine
from opus.redaction import redacted

# The states in which the files are whole and where they will stay. A torrent
# at 100% can still be moving to its save path or being re-checked, and a
# consumer that takes the folder then takes it mid-move.
_COMPLETE = {"uploading", "stalledUP", "pausedUP", "stoppedUP", "queuedUP", "forcedUP"}
_FAILED = {"error", "missingFiles"}
_NO_METADATA = {"metaDL", "forcedMetaDL"}


def _bdecode(data: bytes, i: int = 0):
    if data[i:i + 1] == b"i":
        end = data.index(b"e", i)
        return int(data[i + 1:end]), end + 1
    if data[i:i + 1] == b"l":
        out, i = [], i + 1
        while data[i:i + 1] != b"e":
            value, i = _bdecode(data, i)
            out.append(value)
        return out, i + 1
    if data[i:i + 1] == b"d":
        out, i = {}, i + 1
        while data[i:i + 1] != b"e":
            key, i = _bdecode(data, i)
            value, i = _bdecode(data, i)
            out[key] = value
        return out, i + 1
    colon = data.index(b":", i)
    length = int(data[i:colon])
    start = colon + 1
    return data[start:start + length], start + length


def _bencode(value) -> bytes:
    if isinstance(value, int):
        return b"i%de" % value
    if isinstance(value, bytes):
        return b"%d:%s" % (len(value), value)
    if isinstance(value, list):
        return b"l" + b"".join(_bencode(v) for v in value) + b"e"
    if isinstance(value, dict):
        return b"d" + b"".join(_bencode(k) + _bencode(v) for k, v in sorted(value.items())) + b"e"
    raise TypeError(f"cannot bencode {type(value)}")


def _info(content: bytes) -> dict:
    """A .torrent's info dictionary. What an indexer serves is not always a
    torrent — a login page, an error, a truncated body — and that is the indexer
    failing, not OPUS. Its address is not repeated: the indexer's key rides in it."""
    try:
        meta, _ = _bdecode(content)
    except (IndexError, ValueError, RecursionError) as exc:
        raise EngineError(f"qbittorrent: the indexer served something that is not a "
                          f"torrent: {exc}") from exc
    if not isinstance(meta, dict) or not isinstance(meta.get(b"info"), dict):
        raise EngineError("qbittorrent: the indexer served something that is not a torrent")
    return meta[b"info"]


def _infohash(content: bytes) -> str:
    """The id a .torrent will be tracked by, computed from its info dictionary."""
    return hashlib.sha1(_bencode(_info(content))).hexdigest()


def _text(info: dict, key: bytes) -> str:
    # the .utf-8 twin is the one that is sure of its encoding
    raw = info.get(key + b".utf-8", info.get(key, b""))
    return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else ""


def _path(parts) -> str:
    return "/".join(p.decode("utf-8", "replace") for p in parts if isinstance(p, bytes))


def _tree(node: dict, above: list[bytes]) -> list[ContentFile]:
    """A v2 torrent's file tree: each file is a path of dictionaries ending in
    one keyed by the empty name, which holds its length."""
    files = []
    for name, child in node.items():
        if not isinstance(child, dict):
            continue
        if name == b"":
            files.append(ContentFile(name=_path(above), size=int(child.get(b"length", 0))))
        else:
            files.extend(_tree(child, [*above, name]))
    return files


def _torrent_files(content: bytes) -> list[ContentFile]:
    """The files a .torrent declares, named as qBittorrent names them once it
    holds them: a single file by its own name, the files of a folder under it.

    Padding files a hybrid torrent carries to align pieces are not content and
    qBittorrent does not show them either."""
    info = _info(content)
    root = _text(info, b"name")
    listed = info.get(b"files")
    if isinstance(listed, list):
        files = []
        for entry in listed:
            if not isinstance(entry, dict) or b"p" in entry.get(b"attr", b""):
                continue
            path = _path(entry.get(b"path.utf-8", entry.get(b"path", [])))
            files.append(ContentFile(name=f"{root}/{path}" if root else path,
                                     size=int(entry.get(b"length", 0))))
        return files
    tree = info.get(b"file tree")
    if isinstance(tree, dict):
        files = _tree(tree, [])
        if len(files) == 1 and files[0].name == root:
            return files
        return [ContentFile(name=f"{root}/{f.name}", size=f.size) for f in files]
    return [ContentFile(name=root, size=int(info.get(b"length", 0)))]


def _magnet_hash(magnet: str) -> str | None:
    for xt in parse_qs(urlparse(magnet).query).get("xt", []):
        match = re.fullmatch(r"urn:btih:([0-9a-fA-F]{40}|[A-Za-z2-7]{32})", xt)
        if match:
            ident = match.group(1)
            return (ident if len(ident) == 40 else base64.b32decode(ident.upper()).hex()).lower()
    return None


# A .torrent is a few hundred kilobytes; one of a large season with small
# pieces can reach several megabytes, and anything past that is not a torrent.
_TORRENT_MAX_BYTES = 16 * 1024 * 1024
_TORRENT_TIMEOUT = httpx.Timeout(connect=5, read=15, write=10, pool=5)
_TORRENT_BUDGET_SECONDS = 30


class QbittorrentEngine(ServiceEngine, Grabber):
    async def _login(self, client) -> None:
        resp = await client.post("/api/v2/auth/login", data={
            "username": self.cred("user") or "",
            "password": self.secret("password"),
        })
        # qBittorrent 5.x replies 204 (empty) + SID cookie on success; older
        # builds reply 200 "Ok." — bad credentials come back 200 "Fails."
        if not (resp.status_code == 204 or
                (resp.status_code == 200 and resp.text.strip() == "Ok.")):
            raise EngineError(f"{self.name}: login failed: "
                              f"{resp.status_code} {resp.text.strip()}")

    async def probe(self) -> EngineHealth:
        async with self.http(15) as client:
            await self._login(client)
            resp = await client.get("/api/v2/app/version")
            resp.raise_for_status()
        reason = await self.cut_off()
        if reason:
            return EngineHealth(False, reason)
        return EngineHealth(True, f"qBittorrent {resp.text.strip()}")

    async def cut_off(self) -> str | None:
        """After its tunnel reconnects, qBittorrent keeps answering its API but
        reaches no peer again: DHT stays at zero nodes and every magnet waits
        for its metadata for ever. A restart of qBittorrent alone mends it."""
        async with self.http(15) as client:
            await self._login(client)
            info = await client.get("/api/v2/transfer/info")
            info.raise_for_status()
            prefs = await client.get("/api/v2/app/preferences")
            prefs.raise_for_status()
        connection = info.json().get("connection_status", "")
        if connection == "disconnected":
            return "qBittorrent has no connection"
        if prefs.json().get("dht") and not info.json().get("dht_nodes"):
            return f"qBittorrent reaches no DHT node ({connection})"
        return None

    async def _save_root(self, client) -> str:
        resp = await client.get("/api/v2/app/preferences")
        resp.raise_for_status()
        root = resp.json().get("save_path", "")
        if not root:
            raise EngineError(f"{self.name}: instance reports no default save path")
        return root.rstrip("/")

    async def _ensure_category(self, client, namespace: str, save_path: str) -> None:
        resp = await client.post("/api/v2/torrents/createCategory", data={
            "category": namespace, "savePath": save_path,
        })
        if resp.status_code == 409:  # already exists — hold it to the same path
            resp = await client.post("/api/v2/torrents/editCategory", data={
                "category": namespace, "savePath": save_path,
            })
        if resp.status_code not in (200, 204):
            raise EngineError(f"{self.name}: category {namespace!r} could not be set to "
                              f"{save_path!r}: {resp.status_code} {resp.text.strip()}")

    async def ensure_namespace(self, namespace: str) -> None:
        async with self.http(30) as client:
            await self._login(client)
            root = await self._save_root(client)
            await self._ensure_category(client, namespace, f"{root}/{namespace}")

    async def inspect(self, grab_ref: dict) -> Contents:
        """Read the .torrent the release points at and report the files it
        declares, fetched the way a grab fetches it. A magnet holds no file list
        until the swarm sends it, so it is said that nothing can be seen yet —
        the job's status carries the list once qBittorrent has it."""
        link = grab_ref.get("magnet") or grab_ref.get("torrent_url")
        if not link:
            return Contents(available=False, detail="the release carries no torrent link")
        if link.startswith("magnet:"):
            return Contents(available=False, detail="a magnet carries no file list until "
                                                    "its metadata arrives from the swarm")
        try:
            found = await asyncio.wait_for(
                release_link.fetch(link, self.config.indexer_proxy, timeout=_TORRENT_TIMEOUT,
                                   limit=_TORRENT_MAX_BYTES),
                _TORRENT_BUDGET_SECONDS)
        except Exception as exc:
            # not being able to look is not the same as looking and seeing nothing
            return Contents(available=False,
                            detail=redacted(f"the torrent could not be read: "
                                            f"{str(exc) or type(exc).__name__}"))
        if isinstance(found, str):
            return Contents(available=False, detail="the link leads to a magnet, which carries "
                                                    "no file list until its metadata arrives")
        try:
            files = _torrent_files(found)
        except EngineError as exc:
            return Contents(available=False, detail=str(exc))
        return Contents(available=True, files=files, detail=f"{len(files)} files declared")

    async def grab(self, grab_ref: dict, namespace: str) -> dict:
        title = grab_ref.get("title", "")
        link = grab_ref.get("magnet") or grab_ref["torrent_url"]
        try:
            found = (link if link.startswith("magnet:")
                     else await release_link.fetch(link, self.config.indexer_proxy, timeout=60))
        except (httpx.HTTPError, EngineError) as exc:
            raise ReleaseUnreachable(
                f"{self.name}: the torrent could not be read: "
                f"{str(exc) or type(exc).__name__}") from exc
        if isinstance(found, str):
            infohash = _magnet_hash(found)
            if not infohash:
                raise EngineError(f"{self.name}: the magnet carries no infohash")
        else:
            # tracked by the infohash computed here, not one qBittorrent picked
            infohash = _infohash(found)
        async with self.http(60) as client:
            await self._login(client)
            await self._ensure_category(client, namespace, f"{await self._save_root(client)}/{namespace}")
            if isinstance(found, str):
                resp = await client.post("/api/v2/torrents/add", data={
                    "urls": found, "category": namespace,
                })
            else:
                resp = await client.post(
                    "/api/v2/torrents/add",
                    files={"torrents": ("release.torrent", found,
                                        "application/x-bittorrent")},
                    data={"category": namespace},
                )
            infohash = self._added_hash(resp, infohash)
        return {"hash": infohash, "title": title, "category": namespace}

    def _added_hash(self, resp, computed: str) -> str:
        """Confirm the add and settle on the hash the job is tracked by.

        qBittorrent 5.2 answers with JSON counts and the ids it accepted; older
        builds answer with plain "Ok." or "Fails.". The id the server reports is
        the one it will answer status queries for, so it wins over the hash
        computed from the torrent file — they agree, but only one of them is
        authoritative."""
        if resp.status_code not in (200, 204):
            raise EngineError(f"{self.name}: add failed: "
                              f"{resp.status_code} {resp.text.strip()}")
        body = resp.text.strip()
        if body.startswith("{"):
            data = resp.json()
            if data.get("failure_count") or not data.get("success_count"):
                raise EngineError(f"{self.name}: add rejected: {body}")
            added = data.get("added_torrent_ids") or []
            return added[0].lower() if added else computed
        # the older plain-text reply says "Fails." on a rejected add
        if "fail" in body.lower():
            raise EngineError(f"{self.name}: add failed: {resp.status_code} {body}")
        return computed

    async def _torrent(self, client, infohash: str) -> dict | None:
        resp = await client.get("/api/v2/torrents/info", params={"hashes": infohash})
        resp.raise_for_status()
        torrents = resp.json()
        return torrents[0] if torrents else None

    async def _files(self, client, infohash: str) -> list[ContentFile]:
        resp = await client.get("/api/v2/torrents/files", params={"hash": infohash})
        resp.raise_for_status()
        return [ContentFile(name=f.get("name", ""), size=int(f.get("size") or 0))
                for f in resp.json() if isinstance(f, dict) and f.get("name")]

    async def status(self, job_ref: dict) -> JobStatus:
        async with self.http(15) as client:
            await self._login(client)
            torrent = await self._torrent(client, job_ref["hash"])
            if torrent is None:
                return unseen("not in qBittorrent")
            state = torrent.get("state", "")
            if state in _FAILED:
                return JobStatus(state="failed", detail=f"qBittorrent state: {state}")
            # a magnet still fetching its metadata has no files to list yet
            files = [] if state in _NO_METADATA else await self._files(client, job_ref["hash"])
        if state in _COMPLETE:
            return JobStatus(state="complete", progress=1.0, detail=torrent.get("name", ""),
                             files=files)
        eta = torrent.get("eta")
        return JobStatus(
            state="downloading", progress=float(torrent.get("progress", 0)),
            speed_bps=torrent.get("dlspeed"),
            # qBittorrent parks an unknown ETA at 8640000 (100 days)
            eta_seconds=eta if isinstance(eta, int) and eta < 8640000 else None,
            detail=f"{state} — {torrent.get('num_seeds', 0)} seeds",
            files=files,
        )

    async def completed_path(self, job_ref: dict) -> str:
        async with self.http(15) as client:
            await self._login(client)
            torrent = await self._torrent(client, job_ref["hash"])
            if torrent is None:
                raise EngineError(f"{self.name}: torrent {job_ref['hash']} is gone")
            content_path = torrent.get("content_path", "")
            if not content_path:
                raise EngineError(f"{self.name}: torrent {job_ref['hash']} has no content path")
            root = await self._save_root(client)
        return self.landing_path(content_path, root)

    async def cancel(self, job_ref: dict) -> None:
        async with self.http(30) as client:
            await self._login(client)
            resp = await client.post("/api/v2/torrents/delete", data={
                "hashes": job_ref["hash"], "deleteFiles": "true",
            })
            resp.raise_for_status()
