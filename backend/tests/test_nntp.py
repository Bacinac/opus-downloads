import asyncio

import pytest

from opus.engines import nntp


async def serving(have, password="pw"):
    asked = []
    sessions = []

    async def session(reader, writer):
        sessions.append(writer)
        writer.write(b"200 ready\r\n")
        while line := (await reader.readline()).decode().strip():
            verb, _, rest = line.partition(" ")
            if verb == "AUTHINFO" and rest.startswith("USER"):
                writer.write(b"381 more\r\n")
            elif verb == "AUTHINFO":
                writer.write(b"281 ok\r\n" if rest == f"PASS {password}" else b"481 no\r\n")
            elif verb == "STAT":
                asked.append(rest)
                writer.write(b"223 0 " + rest.encode() + b"\r\n" if rest.strip("<>") in have
                             else b"430 no such article\r\n")
            elif verb == "QUIT":
                writer.write(b"205 bye\r\n")
                break
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(session, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1], asked, sessions


async def test_the_articles_the_server_lacks_are_counted():
    server, port, asked, _ = await serving({"a@x", "c@x"})
    async with server:
        gone = await nntp.absent("127.0.0.1", port, False, "u", "pw", ["a@x", "<b@x>", "c@x", "d@x"])
    assert gone == 2
    assert sorted(asked) == ["<a@x>", "<b@x>", "<c@x>", "<d@x>"]


async def test_the_sample_is_split_over_connections_and_none_is_opened_idle():
    server, port, asked, sessions = await serving(set())
    async with server:
        gone = await nntp.absent("127.0.0.1", port, False, "u", "pw",
                                 [f"{n}@x" for n in range(5)], connections=3)
        assert gone == 5 and len(asked) == 5 and len(sessions) == 3
        await nntp.absent("127.0.0.1", port, False, "u", "pw", ["a@x"], connections=3)
        assert len(sessions) == 4


async def test_a_refused_login_is_said():
    server, port, _, _ = await serving(set(), password="right")
    async with server:
        with pytest.raises(nntp.NntpError, match="refused the login"):
            await nntp.absent("127.0.0.1", port, False, "u", "wrong", ["a@x"])


def test_the_sample_spreads_over_the_whole_post():
    ids = [f"{n}@x" for n in range(400)]
    picked = nntp.sample(ids, 40)
    assert len(picked) == 40 and picked[0] == "0@x" and picked[-1] == "390@x"
    assert nntp.sample(ids[:5], 40) == ids[:5]
