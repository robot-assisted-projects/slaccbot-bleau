"""Minimal HTTPS CONNECT relay. Resolve once and connect to that exact public IPv4."""

import asyncio
import ipaddress
import os
import re
import socket

from bleau.media_limits import DOWNLOAD_LIMIT
from bleau.proposal_limits import MODEL_TUNNEL_TIMEOUT


def public(address):
    ip = ipaddress.IPv4Address(address)
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


async def relay(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def connect(reader, writer):
    upstream = None
    try:
        allowed = os.getenv("ONLY_HOST")
        async with asyncio.timeout(
            MODEL_TUNNEL_TIMEOUT if allowed else DOWNLOAD_LIMIT + 30
        ):
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 8)
            match = re.fullmatch(
                rb"CONNECT ([a-zA-Z0-9.-]{1,253}):443 HTTP/1\.[01]",
                request.split(b"\r\n")[0],
            )
            if not match:
                return
            host = match[1].decode().lower()
            if allowed and host != allowed:
                return
            addresses = await asyncio.get_running_loop().getaddrinfo(
                host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM
            )
            address = addresses[0][4][0]
            if not public(address):
                return
            remote, upstream = await asyncio.open_connection(
                address, 443, family=socket.AF_INET
            )
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            async with asyncio.TaskGroup() as group:
                group.create_task(relay(reader, upstream))
                group.create_task(relay(remote, writer))
    except (OSError, ValueError, EOFError, asyncio.LimitOverrunError, ExceptionGroup):
        pass
    finally:
        if upstream:
            upstream.close()
        writer.close()


async def main():
    server = await asyncio.start_server(connect, "0.0.0.0", 8080, limit=8192)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
