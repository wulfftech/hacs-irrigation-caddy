"""Find controllers with the UDP query they answer. No Home Assistant imports.

The controller runs Microchip's TCP/IP stack, whose "announce" service listens on
UDP 30303. A broadcast starting with "D" is answered with two CRLF lines: the
name and the MAC address (seen on firmware ICEthS1-2.0.197). Other devices built
on that stack answer too, so a reply is only a candidate until its status.json
has been read. Broadcasts do not cross subnets.
"""
from __future__ import annotations

import asyncio
import logging
import re
import socket
from typing import Iterable, NamedTuple

_LOGGER = logging.getLogger(__name__)

DISCOVERY_PORT = 30303
DISCOVERY_QUERY = b"Discovery: Who is out there?"
DISCOVERY_TIMEOUT = 2.0

_MAC = re.compile(r"(?:[0-9A-F]{2}-){5}[0-9A-F]{2}", re.IGNORECASE)


class Found(NamedTuple):
    host: str
    name: str
    mac: str  # twelve upper-case hex digits


def normalise_mac(mac: str) -> str:
    return re.sub(r"[^0-9A-F]", "", mac.upper())


def parse_reply(data: bytes, host: str) -> Found | None:
    lines = [line.strip(" \0\t") for line in data.decode("ascii", "replace").split("\r\n")]
    if len(lines) < 2 or not _MAC.fullmatch(lines[1]):
        return None
    return Found(host, lines[0], normalise_mac(lines[1]))


class _Listener(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.found: dict[str, Found] = {}

    def datagram_received(self, data: bytes, addr) -> None:
        reply = parse_reply(data, addr[0])
        if reply is not None:
            self.found[reply.host] = reply

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("Discovery socket error: %s", exc)


async def async_discover(
    targets: Iterable[str], port: int = DISCOVERY_PORT, timeout: float = DISCOVERY_TIMEOUT
) -> list[Found]:
    """Send the query to each target and collect replies for ``timeout`` seconds.

    A network that cannot be used gives an empty list, never an error.
    """
    try:
        transport, listener = await asyncio.get_running_loop().create_datagram_endpoint(
            _Listener, local_addr=("0.0.0.0", 0), family=socket.AF_INET, allow_broadcast=True
        )
    except OSError as err:
        _LOGGER.debug("Could not open a discovery socket: %s", err)
        return []
    try:
        for target in targets:
            try:
                transport.sendto(DISCOVERY_QUERY, (target, port))
            except OSError as err:
                _LOGGER.debug("Could not send the discovery query to %s: %s", target, err)
        await asyncio.sleep(timeout)
    finally:
        transport.close()
    return sorted(listener.found.values())
