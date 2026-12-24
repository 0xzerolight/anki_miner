"""Plain sentences for the failures that several downloaders report."""

from __future__ import annotations

from pathlib import Path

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


def disk_full_message(folder: Path) -> str:
    """What to do about a download that ran out of room in *folder*."""
    return f"The disk that holds {folder} is full. Free some space, then try again."


def is_offline(text: str) -> bool:
    """Whether an error's *text* says this computer could not reach the network."""
    lowered = text.lower()
    return any(marker in lowered for marker in _OFFLINE_MARKERS)
