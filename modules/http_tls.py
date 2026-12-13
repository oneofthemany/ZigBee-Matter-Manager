"""One shared TLS context for short-lived httpx clients on hot paths.

httpx builds a new SSLContext and loads the CA bundle for every client that is
not handed one, which costs tens of ms on the hub's CPU per call.
"""
from __future__ import annotations

import functools
import ssl


@functools.lru_cache(maxsize=1)
def ssl_context() -> ssl.SSLContext:
    """The default verifying context, built once; pass as httpx's verify=."""
    import httpx
    return httpx.create_ssl_context()
