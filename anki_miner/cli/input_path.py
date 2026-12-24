"""One reading of a path another program passes in, for the command line and ``--api`` alike."""

from __future__ import annotations

import os
from pathlib import Path


def abs_path(value: str) -> Path:
    """An input path made absolute against the caller's working folder.

    Only the caller's own home is expanded (``~`` and ``~/...``). Any other
    leading ``~`` is part of a file name (``~ep.srt``, an editor's temp file),
    not ``~user``: pathlib would look up a user of that name, raise when there
    is none, and read from that user's home when there is.
    """
    path = Path(value)
    if value == "~" or value.startswith(("~/", "~" + os.sep)):
        path = path.expanduser()
    return path.resolve()
