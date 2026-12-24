"""Plain sentences for the network failures that several downloaders report."""

from __future__ import annotations

NO_INTERNET = "No internet connection."

#: How requests, urllib and yt-dlp spell a host name that did not resolve, or no
#: route at all, on Linux, macOS and Windows. Lower-case.
_OFFLINE_MARKERS = (
    "failed to resolve",
    "temporary failure in name resolution",
    "name or service not known",
    "no address associated with hostname",
    "nodename nor servname provided",
    "getaddrinfo failed",
    "network is unreachable",
)


def is_offline(text: str) -> bool:
    """Whether an error's *text* says this computer could not reach the network."""
    lowered = text.lower()
    return any(marker in lowered for marker in _OFFLINE_MARKERS)
