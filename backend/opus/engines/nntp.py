"""Whether a usenet post's articles are still on the provider, asked before the
post is queued. SABnzbd learns that an article is gone only when it asks for
it, and it asks for one job at a time, so a post taken down from the provider
otherwise waits behind every download ahead of it just to fail."""

import asyncio
import ssl

SAMPLE = 40
# Newshosting answers STAT one at a time, about a second each, pipelined or
# not, so the sample is split over connections; with SABnzbd's own twenty
# this stays well inside the provider's limit.
CONNECTIONS = 8


class NntpError(Exception):
    pass


def sample(message_ids: list[str], size: int = SAMPLE) -> list[str]:
    """Spread over the whole post: a takedown can leave the first files whole."""
    if len(message_ids) <= size:
        return list(message_ids)
    step = len(message_ids) / size
    return [message_ids[int(i * step)] for i in range(size)]


async def absent(host: str, port: int, use_ssl: bool, username: str, password: str,
                 message_ids: list[str], connections: int = CONNECTIONS) -> int:
    """How many of `message_ids` the server says it does not have."""
    parts = [message_ids[i::connections] for i in range(connections)]
    tasks = [asyncio.create_task(_absent(host, port, use_ssl, username, password, part))
             for part in parts if part]
    try:
        return sum(await asyncio.gather(*tasks))
    finally:
        for task in tasks:
            task.cancel()


async def _absent(host: str, port: int, use_ssl: bool, username: str, password: str,
                  message_ids: list[str]) -> int:
    reader, writer = await asyncio.open_connection(
        host, port, ssl=ssl.create_default_context() if use_ssl else None)

    async def answer() -> str:
        line = await reader.readline()
        if not line:
            raise NntpError("the server closed the connection")
        return line.decode("utf-8", "replace").strip()

    async def command(text: str) -> str:
        writer.write(f"{text}\r\n".encode())
        await writer.drain()
        return await answer()

    try:
        greeting = await answer()
        if not greeting.startswith(("200", "201")):
            raise NntpError(f"the server greeted with {greeting[:60]!r}")
        if username:
            said = await command(f"AUTHINFO USER {username}")
            if said.startswith("381"):
                said = await command(f"AUTHINFO PASS {password}")
            if not said.startswith("281"):
                raise NntpError(f"the server refused the login: {said[:60]!r}")
        writer.write("".join(f"STAT <{mid.strip('<>')}>\r\n" for mid in message_ids).encode())
        await writer.drain()
        gone = 0
        for _ in message_ids:
            said = await answer()
            if said.startswith(("430", "423")):
                gone += 1
            elif not said.startswith("223"):
                raise NntpError(f"STAT was answered {said[:60]!r}")
        writer.write(b"QUIT\r\n")
        await writer.drain()
        return gone
    finally:
        writer.close()
