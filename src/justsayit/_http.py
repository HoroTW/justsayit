"""Shared HTTP utilities: retry-capable urllib wrapper."""
from __future__ import annotations

import http.client
import logging
import socket
import time
import urllib.error
import urllib.request

log = logging.getLogger(__name__)

_RETRYABLE_CODES = frozenset({408, 409, 425, 429, 500, 502, 503, 504})

# How long connecting may take, and how long a peer may leave data unacknowledged.
# Separate from request timeouts: a reachable server may think for much longer.
UNREACHABLE_SECONDS = 5


def drop_when_unreachable(sock: socket.socket) -> None:
    """Let the kernel fail *sock* once the peer is gone, e.g. after Wi-Fi drops.

    Keepalive covers waiting for a reply; the user timeout also covers sending.
    """
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 2)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 1)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, UNREACHABLE_SECONDS * 1000)


class _QuickConnect:
    def connect(self) -> None:
        timeout, self.timeout = self.timeout, UNREACHABLE_SECONDS
        try:
            super().connect()
        finally:
            self.timeout = timeout
        drop_when_unreachable(self.sock)
        # urllib leaves a sentinel here when the caller gave no timeout.
        self.sock.settimeout(
            timeout if isinstance(timeout, (int, float)) else socket.getdefaulttimeout()
        )


class _HTTPConnection(_QuickConnect, http.client.HTTPConnection):
    pass


class _HTTPSConnection(_QuickConnect, http.client.HTTPSConnection):
    pass


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_HTTPSConnection, req)


urllib.request.install_opener(urllib.request.build_opener(_HTTPHandler, _HTTPSHandler))


def request_with_retry(
    req: urllib.request.Request,
    *,
    timeout: float,
    retries: int,
    delay: float,
    label: str = "HTTP",
) -> bytes:
    """Execute *req* with retry on transient errors, returning the response body."""
    attempts = 1 + max(0, retries)
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            retryable = exc.code in _RETRYABLE_CODES
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                detail = ""
            if not retryable or attempt >= attempts:
                raise RuntimeError(
                    f"{label} endpoint returned HTTP {exc.code}: {exc.reason}\n  {detail}"
                ) from exc
            log.warning(
                "%s request failed with HTTP %d; retrying %d/%d in %.1fs",
                label, exc.code, attempt, attempts - 1, delay,
            )
        except (urllib.error.URLError, TimeoutError) as exc:
            reason = getattr(exc, "reason", exc)
            if attempt >= attempts:
                raise RuntimeError(f"{label} request failed: {reason}") from exc
            log.warning(
                "%s request failed; retrying %d/%d in %.1fs: %s",
                label, attempt, attempts - 1, delay, reason,
            )
        time.sleep(max(0.0, delay))
    raise AssertionError("unreachable")
