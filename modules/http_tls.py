"""One shared TLS context for short-lived httpx clients on hot paths: httpx
otherwise loads the CA bundle into a new SSLContext for every client."""
from __future__ import annotations

import functools
import ssl


@functools.lru_cache(maxsize=1)
def ssl_context() -> ssl.SSLContext:
    """The default verifying context, built once; pass as httpx's verify=."""
    import httpx
    return httpx.create_ssl_context()
