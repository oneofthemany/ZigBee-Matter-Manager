"""Shared TLS context for the manager's httpx clients.

httpx loads the CA bundle into a new SSLContext for every client not handed
one, and /status opens about ten clients. See docs/upgrades.md §Manager load.
"""
from __future__ import annotations

import functools
import ssl


@functools.lru_cache(maxsize=1)
def ssl_context() -> ssl.SSLContext:
    """The default verifying context, built once."""
    import httpx
    return httpx.create_ssl_context()


def uds_transport(sock: str):
    """An httpx transport over a unix socket that reuses ssl_context()."""
    import httpx
    return httpx.AsyncHTTPTransport(uds=sock, verify=ssl_context())
