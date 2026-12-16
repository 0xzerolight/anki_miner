"""Bounded keyframe hints for opt-in video batches."""

import json
import subprocess
from pathlib import Path

from anki_miner.utils.subprocess_utils import no_window_kwargs


def seek_starts(source: Path, probe: str, times: list[int]) -> dict[int, int]:
    """Read one video packet per seek, never scan the episode to build an index.

    This is a cost hint only. Selection still uses the requested timestamps.
    Accept only a complete, ordered set of keyframes on the validated ms clock.
    """
    if not 16 <= len(times) <= 256 or not 0 <= times[0] <= times[-1] < 86400000:
        return {}
    intervals = ",".join(f"{ms / 1000:.3f}%+#1" for ms in times)
    try:
        result = subprocess.run(
            [
                probe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-read_intervals",
                intervals,
                "-show_packets",
                "-show_entries",
                "packet=pts,pos,flags",
                "-of",
                "json",
                str(source),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=1,
            **no_window_kwargs(),
        )
        if result.returncode or result.stderr:
            return {}
        packets = json.loads(result.stdout)["packets"]
        starts = {}
        previous = position = -1
        for ms, packet in zip(times, packets, strict=True):
            keyframe = packet["pts"]
            if (
                type(keyframe) is not int
                or not max(0, previous) <= keyframe <= ms
                or not packet["flags"].startswith("K")
            ):
                return {}
            # Equal timestamps on opposite sides of a discontinuity are
            # not proof that the decoder starts at the same packet.
            offset = int(packet["pos"])
            if offset < 0 or offset < position or (keyframe == previous) != (offset == position):
                return {}
            position = offset
            starts[ms] = previous = keyframe
        return starts
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
        return {}
