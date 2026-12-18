"""Bundled engines that answer their API but no longer reach the world they
fetch from. Such an engine looks healthy to everything that only asks it
something, while every download in it stands still."""

import asyncio
import logging
import time

from opus import provision
from opus.engines.base import EngineMode
from opus.engines.registry import build_engines
from opus.settings_store import current_runtime

log = logging.getLogger(__name__)

_EVERY_SECONDS = 120
# a freshly started engine takes a while to find its first peers
_GRACE_SECONDS = 600

_cut_since: dict[str, float] = {}
_restarted: set[str] = set()
_given_up: set[str] = set()


async def watch() -> None:
    while True:
        await asyncio.sleep(_EVERY_SECONDS)
        try:
            await sweep()
        except Exception:
            log.exception("watching the bundled engines failed")


async def sweep() -> None:
    """Restart an engine cut off for longer than the grace, once per spell: one
    a restart did not mend is left alone and reported, since restarting it
    again would only interrupt it for the same result."""
    for engine in build_engines(await current_runtime()):
        if engine.mode is not EngineMode.BUNDLED or not engine.enabled:
            continue
        name = engine.name
        try:
            reason = await engine.cut_off()
        except Exception:
            # an engine that does not answer at all is a red card already, and
            # provisioning is what brings a stopped container back
            continue
        if reason is None:
            if name in _restarted:
                log.warning("%s reaches the world again", name)
            _cut_since.pop(name, None)
            _restarted.discard(name)
            _given_up.discard(name)
            continue
        now = time.monotonic()
        since = _cut_since.setdefault(name, now)
        if now - since < _GRACE_SECONDS or name in _given_up:
            continue
        if name in _restarted:
            _given_up.add(name)
            log.error("%s is still cut off %d min after it was restarted: %s",
                      name, (now - since) // 60, reason)
            continue
        log.warning("%s has been cut off for %d min (%s); restarting it",
                    name, (now - since) // 60, reason)
        await provision.restart(engine.spec)
        _restarted.add(name)
        _cut_since[name] = time.monotonic()
