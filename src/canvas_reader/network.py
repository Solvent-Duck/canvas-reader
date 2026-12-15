"""DNS-pinned public-network transport for untrusted file redirect destinations."""

import asyncio
import ipaddress
import socket

import httpcore
import httpx
from httpcore._backends.auto import AutoBackend


class PublicNetworkBackend:
    def __init__(self):
        self.delegate = AutoBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        # Connect to the exact validated IP; httpcore still uses the original hostname for TLS/SNI.
        async with asyncio.timeout(timeout):
            addresses = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
            if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
                raise httpcore.ConnectError("Non-public download destination rejected.")
            last_error = None
            for address in addresses:
                try:
                    return await self.delegate.connect_tcp(
                        address[4][0],
                        port,
                        timeout=timeout,
                        local_address=local_address,
                        socket_options=socket_options,
                    )
                except (OSError, httpcore.ConnectError, httpcore.ConnectTimeout) as error:
                    last_error = error
            raise httpcore.ConnectError("Could not connect to the public download host.") from last_error

    async def connect_unix_socket(self, *args, **kwargs):
        raise httpcore.ConnectError("Unix socket downloads are not permitted.")

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)


def download_transport():
    transport = httpx.AsyncHTTPTransport(retries=0)
    # This narrow adapter is covered by tests and tied to pinned httpx/httpcore versions.
    transport._pool._network_backend = PublicNetworkBackend()
    return transport
