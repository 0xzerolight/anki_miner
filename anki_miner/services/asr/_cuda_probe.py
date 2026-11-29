"""Standalone subprocess probe for the ctranslate2 CUDA device count.

This module is spawned as a *child process* by
:func:`anki_miner.services.asr._engine.cuda_device_count_isolated` (and, in a
frozen bundle, re-entered via the ``ANKI_MINER_ASR_CUDA_PROBE`` env var in
``gui.app.main()``), the twin of ``_vulkan_probe``. ``ctranslate2``'s
``get_cuda_device_count`` keeps the GIL through CUDA driver init, over a second
on a cold driver, so counting in the GUI process stalled the window while it
was being built. Here only this child waits on the driver, and a driver crash
kills only this child.

Contract: print a single integer to stdout and exit 0. On ANY error (no
``ctranslate2``, a broken CUDA runtime) print ``0`` and exit 0, never a nonzero
exit and never a traceback on stdout, so the parent always parses a clean number.

Internal-but-tested: ``tests/unit/test_asr_cuda_probe.py`` imports this private
module directly. The module path is what the parent runs under ``-m``; do not
rename it.
"""

import logging
import sys

logger = logging.getLogger(__name__)


def main() -> int:
    """Print the ctranslate2 CUDA device count to stdout; always exit 0."""
    try:
        from anki_miner.services.asr.asr_pack_installer import ensure_asr_pack_on_syspath

        # The parent counted from the engine pack it put on sys.path at boot;
        # this fresh interpreter must import that same ctranslate2.
        ensure_asr_pack_on_syspath()

        import ctranslate2  # noqa: PLC0415  (intentional function-local import)

        print(int(ctranslate2.get_cuda_device_count()))
        return 0
    except Exception as exc:  # noqa: BLE001 — any failure means "no usable CUDA device"
        # Bucket B: an absent optional CUDA accelerator is a normal fallback.
        logger.debug("ASR CUDA child probe: devices=0 exc=%s", type(exc).__name__)
        print("0")
        return 0


if __name__ == "__main__":
    sys.exit(main())
