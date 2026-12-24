"""Import seam for faster-whisper.

This module is the ONLY place in the codebase that touches faster_whisper
names. All other ASR code imports through these three functions so that:

1. Default CI (no ``[asr]`` extra) stays green — no ImportError at module load.
2. Unit tests can monkeypatch ``available``, ``get_whisper_model_cls``, and
   ``get_download_fn`` without importing the real library.

Never add ``import faster_whisper`` at module top level.

The whisper.cpp (pywhispercpp) seam below mirrors the same discipline: no
top-level ``import pywhispercpp`` or ``import ctypes``; ``whisper_cpp_available``
and ``vulkan_device_count`` never raise; and the Vulkan device count is probed
in a *subprocess* (a broken Vulkan driver can C-abort uncatchably — isolating it
in a child means the abort kills only the child and the parent reads a clean 0).

Internal-but-tested: this private module (leading underscore) has no public facade —
``tests/unit/test_asr_engine.py`` (and the subtitle-tab tests) import it directly and
monkeypatch its seam functions. The underscore stays and the module path is a stable
test surface; do not rename it.
"""

import contextlib
import importlib.util
import logging
import os
import subprocess
import sys
import threading
import time
from enum import Enum, auto
from pathlib import Path

from anki_miner.utils.subprocess_log import log_command, log_command_result, tail_for_log
from anki_miner.utils.subprocess_utils import no_window_kwargs

logger = logging.getLogger(__name__)

#: Operation label for the out-of-process Vulkan device-count probe.
_VULKAN_PROBE_OP = "ASR Vulkan probe"
#: Operation label for the out-of-process CUDA device-count probe.
_CUDA_PROBE_OP = "ASR CUDA probe"
#: Both children are answered by a 15 s bound: a child still running then reads as 0.
_DEVICE_PROBE_TIMEOUT_S = 15


def _captured_stderr(exc: BaseException) -> str:
    """Return whatever stderr a failed ``subprocess.run`` managed to capture."""
    # TimeoutExpired and CalledProcessError both carry the partial output;
    # a spawn OSError carries none, and str/bytes both occur.
    raw = getattr(exc, "stderr", None)
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    return raw if isinstance(raw, str) else ""


def available() -> bool:
    """Return True iff faster-whisper AND its native backend are importable.

    Uses ``importlib.util.find_spec`` so no actual import occurs (and no
    initialisation side-effects). Both ``faster_whisper`` and ``ctranslate2``
    must be findable; missing either returns False.
    """
    return (
        importlib.util.find_spec("faster_whisper") is not None and importlib.util.find_spec("ctranslate2") is not None
    )


def get_whisper_model_cls():
    """Return ``faster_whisper.WhisperModel`` (function-local import).

    Raises:
        ImportError: If faster_whisper is not installed.
    """
    import faster_whisper  # noqa: PLC0415  (intentional function-local import)

    return faster_whisper.WhisperModel


def get_download_fn():
    """Return ``faster_whisper.download_model`` (function-local import).

    Raises:
        ImportError: If faster_whisper is not installed.
    """
    import faster_whisper  # noqa: PLC0415  (intentional function-local import)

    return faster_whisper.download_model


def download_connection_errors() -> tuple[type[Exception], ...]:
    """What the function above raises when the connection fails (function-local imports).

    huggingface_hub reports an unreachable Hub as ``LocalEntryNotFoundError``
    and lets its HTTP client's own errors through mid-transfer: httpx since
    1.0, requests before that.
    """
    import requests  # noqa: PLC0415

    errors: list[type[Exception]] = [
        requests.ConnectionError,
        requests.Timeout,
        requests.exceptions.ChunkedEncodingError,
    ]
    with contextlib.suppress(ImportError):
        import httpx  # noqa: PLC0415

        errors.append(httpx.TransportError)
    with contextlib.suppress(ImportError):
        from huggingface_hub.errors import LocalEntryNotFoundError  # noqa: PLC0415

        errors.append(LocalEntryNotFoundError)
    return tuple(errors)


# Per-process memo: the reason the first CT2 CUDA attempt failed, or None while
# CUDA is still worth trying. ctranslate2 loads cuBLAS/cuDNN through
# function-local statics whose initialiser throws when a DLL is missing
# (src/cuda/cublas_stub.cc, get_so_handle / load_symbol); re-entering such a
# static after it threw never returns in the MSVC build, so the SECOND CUDA
# attempt in one Windows process hangs inside model construction where the first
# one raised (the Linux build re-runs the initialiser and throws again). The
# transcriber records the first failure here and every later probe reports 0
# devices, so no later queue re-enters that code until the app restarts.
# Whole-class on purpose: from Python there is no telling which CT2 static
# threw, and a queue already ran on CPU after one failure. A restart is the
# only reset - none for a mid-session CUDA-pack install, since that retry is
# the hang.
_CT2_CUDA_UNUSABLE: str | None = None


def mark_ct2_cuda_unusable(reason: str) -> None:
    """Record the first CT2 CUDA failure of this process; later calls are no-ops."""
    global _CT2_CUDA_UNUSABLE
    if _CT2_CUDA_UNUSABLE is not None:
        return
    _CT2_CUDA_UNUSABLE = reason
    logger.warning(
        "ASR: CUDA disabled for the rest of this session (%s). Restart the app to try the GPU again.",
        reason,
    )


def ct2_cuda_unusable() -> str | None:
    """The reason CUDA is off for this process, or None while it is still worth trying."""
    return _CT2_CUDA_UNUSABLE


def _reset_ct2_cuda_state() -> None:
    """Forget a recorded CUDA failure (test helper)."""
    global _CT2_CUDA_UNUSABLE
    _CT2_CUDA_UNUSABLE = None


def cuda_device_count() -> int:
    """Return the number of usable CUDA devices, or 0 on ANY failure.

    Function-local ``ctranslate2`` import (the same no-top-level-import rule as
    the rest of this seam) so default CI without the ``[asr]`` extra stays green.
    Degrades to 0 on anything — ImportError (extra not installed), OSError (a
    broken native CUDA runtime), or any other surprise — so callers can treat a
    nonzero return as "a GPU is present and usable" without their own guard.
    Also 0 once this process recorded a CT2 CUDA failure (see
    :func:`mark_ct2_cuda_unusable`), so the engine cascade routes 'auto' to
    whisper.cpp or CPU without touching CT2's CUDA setup again.
    """
    if _CT2_CUDA_UNUSABLE is not None:
        logger.debug("ASR CUDA probe: devices=0 reason=ct2_cuda_unusable")
        return 0
    try:
        import ctranslate2  # noqa: PLC0415  (intentional function-local import)

        count = int(ctranslate2.get_cuda_device_count())
        logger.debug("ASR CUDA probe: devices=%d", count)
        return count
    except MemoryError:
        raise  # never degrade a real allocation failure to "no GPU" (service_factory.py policy)
    except Exception as exc:  # noqa: BLE001 — any failure means "no usable GPU"
        # Bucket B: an absent optional CUDA accelerator is a normal fallback.
        logger.debug("ASR CUDA probe: devices=0 exc=%s: %s", type(exc).__name__, exc)
        return 0


def cuda_device_count_isolated() -> int:
    """:func:`cuda_device_count`, counted in a child process; 0 on ANY failure.

    For Settings -> Subtitles, whose probe runs while the window is being built.
    ``ctranslate2.get_cuda_device_count`` is a pybind11 call that keeps the GIL
    through CUDA driver init (~1.3 s measured), so even off-thread it froze the
    GUI thread at every start on an NVIDIA machine. Here the parent only waits
    on the child (GIL released), and a CUDA crash kills only the child (perf).

    The child (``_cuda_probe``) puts the ASR pack on ``sys.path`` first, as boot
    does here, so it imports the same ``ctranslate2``. Not memoized, on purpose:
    after an in-session engine-pack install the panel drops its own cached count
    and asks again, and that answer must come from a new child that sees the new
    ``ctranslate2``. Transcription keeps the in-process :func:`cuda_device_count`.
    """
    if _CT2_CUDA_UNUSABLE is not None:
        logger.debug("ASR CUDA probe: devices=0 reason=ct2_cuda_unusable")
        return 0
    return _child_device_count(_CUDA_PROBE_OP, "anki_miner.services.asr._cuda_probe", "ANKI_MINER_ASR_CUDA_PROBE")


# ---------------------------------------------------------------------------
# whisper.cpp (pywhispercpp) seam — Vulkan-accelerated transcription backend
# ---------------------------------------------------------------------------

# Glob patterns for the ggml-vulkan shared library across platforms. Only the
# Vulkan ggml backend is matched — the CPU wheel ships libggml/libggml-cpu but
# never libggml-vulkan, so a hit here means a GPU-capable build is installed.
_GGML_VULKAN_GLOBS = (
    "libggml-vulkan*.so*",  # Linux
    "ggml-vulkan*.dll",  # Windows
    "libggml-vulkan*.dylib",  # macOS
)

# Glob for the ggml dispatcher lib that exports ggml_backend_load_all[_from_path].
# NOT libggml-base / -cpu / -vulkan (those are backend MODULES); the plain
# dispatcher is what registers them into ggml's backend registry.
_GGML_CORE_GLOBS = (
    # Linux. MUST be "libggml*.so*", not "libggml.so*": auditwheel renames the
    # dispatcher to a hashed soname (e.g. libggml-9964a741.so.0.9.8) in the shipped
    # wheel, and "libggml.so*" would NOT match that (the '-' after libggml breaks it),
    # leaving the registry unloaded -> GGML_ASSERT(device) abort in the bundle. The
    # -base/-cpu/-vulkan backend modules this also matches are removed by the exclude
    # filter in _find_ggml_core_lib (a hex hash never starts with base/cpu/vulkan).
    "libggml*.so*",
    "ggml*.dll",  # Windows (ggml.dll not hashed by delvewheel)
    "libggml*.dylib",  # macOS (not shipped, kept for symmetry)
)


class _BackendState(Enum):
    UNTRIED = auto()
    SUCCEEDED = auto()
    FAILED = auto()


_GGML_BACKEND_STATES = {
    "ggml_backend_load_all_from_path": _BackendState.UNTRIED,
    "ggml_backend_load_all": _BackendState.UNTRIED,
}


def _ggml_lib_search_dirs() -> list[Path]:
    """Dirs that may hold the ggml DL backend modules (cpu + vulkan).

    Same set :func:`_find_ggml_vulkan_lib` scans: the pywhispercpp package dir, the
    site-packages / frozen root (``spec.origin.parent.parent``), and any sibling
    ``*.libs`` auditwheel dir (in the frozen bundle: ``_internal/pywhispercpp.libs``).
    Returns ``[]`` when pywhispercpp is absent or introspection fails. Never raises.
    """
    try:
        spec = importlib.util.find_spec("pywhispercpp")
        if spec is None or spec.origin is None:
            return []
        pkg_dir = Path(spec.origin).parent
        site_root = pkg_dir.parent
        dirs: list[Path] = [pkg_dir, site_root]
        for sibling in site_root.glob("*.libs"):
            if sibling.is_dir():
                dirs.append(sibling)
        return dirs
    except MemoryError:
        raise  # never degrade a real allocation failure to "no dirs" (service_factory.py policy)
    except Exception as exc:  # noqa: BLE001 — a missing/odd install means "no dirs"
        # Bucket B: an uninspectable optional install means no backend dirs.
        logger.debug("ASR backend library search: backend=ggml dirs=0 exc=%s: %s", type(exc).__name__, exc)
        return []


def _find_ggml_vulkan_lib() -> Path | None:
    """Locate the bundled ``ggml-vulkan`` shared lib, or None when absent.

    pywhispercpp's wheels bundle their ggml backends in a few places: inside the
    package dir, directly in site-packages alongside the compiled extension, and
    in a sibling ``pywhispercpp.libs`` / ``*.libs`` auditwheel dir. We search all
    of them (via :func:`_ggml_lib_search_dirs`). Returns None for the dev/CPU wheel
    (which has no ggml-vulkan) so :func:`whisper_cpp_available` reports unavailable.
    Never raises — any introspection failure degrades to None.
    """
    try:
        dirs = _ggml_lib_search_dirs()
        if not dirs:
            return None
        pkg_dir = dirs[0]
        for directory in dirs:
            for pattern in _GGML_VULKAN_GLOBS:
                # The package dir is searched recursively (some wheels nest libs
                # under it); the flat dirs use a shallow glob.
                globber = directory.rglob if directory == pkg_dir else directory.glob
                for hit in globber(pattern):
                    if hit.is_file():
                        return hit
        return None
    except MemoryError:
        raise  # never degrade a real allocation failure to "absent" (service_factory.py policy)
    except Exception as exc:  # noqa: BLE001 — a missing/odd install means "no Vulkan lib"
        # Bucket B: an uninspectable optional install means Vulkan is absent.
        logger.debug(
            "ASR backend library search: backend=ggml-vulkan result=absent exc=%s: %s",
            type(exc).__name__,
            exc,
        )
        return None


def _find_ggml_core_lib(search_dirs: list[Path]) -> Path | None:
    """Locate libggml (the dispatcher that exports ggml_backend_load_all*).

    Prefer the plain 'libggml' dispatcher, NOT libggml-base / libggml-cpu /
    libggml-vulkan (those are backends). auditwheel renames it to a hashed
    soname (e.g. ``libggml-<hash>.so``) but it still starts with 'libggml' and is
    NOT one of the -base/-cpu/-vulkan modules. Returns None when absent.
    """
    exclude = (
        "libggml-base",
        "libggml-cpu",
        "libggml-vulkan",
        "ggml-base",
        "ggml-cpu",
        "ggml-vulkan",
    )
    for directory in search_dirs:
        for pattern in _GGML_CORE_GLOBS:
            for hit in directory.glob(pattern):
                if hit.is_file() and not any(hit.name.startswith(x) for x in exclude):
                    return hit
    return None


def ensure_ggml_backends_loaded() -> None:
    """Register the ggml DL backend modules (cpu + vulkan) into ggml's registry.

    The from-source Vulkan wheel is ``GGML_BACKEND_DL=1``: libggml-cpu / libggml-vulkan
    are dlopen MODULES that only enter the backend registry via
    ``ggml_backend_load_all()``. pywhispercpp v1.5.0 never calls it, so the registry is
    empty and ``whisper_backend_init_gpu`` asserts (SIGABRT) on the FIRST ``Model()``.
    This calls ``ggml_backend_load_all_from_path(<dir holding the modules>)`` exactly
    once, BEFORE any Model construction.

    No-op and never raises when: pywhispercpp/ggml-vulkan is absent (dev/CPU wheel),
    libggml can't be located, or both symbols are missing (a non-DL prebuilt wheel
    that already self-registers). Each loader is attempted at most once: success is
    memoized separately from failure, and a failed preferred loader falls through
    to the older no-argument loader.
    """
    if _BackendState.SUCCEEDED in _GGML_BACKEND_STATES.values():
        return
    if _BackendState.UNTRIED not in _GGML_BACKEND_STATES.values():
        return
    try:
        vulkan_lib = _find_ggml_vulkan_lib()
        if vulkan_lib is None:
            return
        backend_dir = vulkan_lib.parent
        dirs = _ggml_lib_search_dirs()
        core = _find_ggml_core_lib(dirs)
        if core is None:
            return

        import ctypes  # noqa: PLC0415  (module stays importable without pywhispercpp)

        # RTLD_GLOBAL so the loaded backend modules resolve libggml/libggml-base
        # symbols against this same handle (matches how whisper.cpp loads them).
        mode = getattr(ctypes, "RTLD_GLOBAL", 0)
        lib = ctypes.CDLL(str(core), mode=mode) if hasattr(ctypes, "RTLD_GLOBAL") else ctypes.CDLL(str(core))

        loaders: tuple[tuple[str, list[object], tuple[object, ...]], ...] = (
            (
                "ggml_backend_load_all_from_path",
                [ctypes.c_char_p],
                (str(backend_dir).encode("utf-8"),),
            ),
            ("ggml_backend_load_all", [], ()),
        )
        for name, argtypes, args in loaders:
            if _GGML_BACKEND_STATES[name] is not _BackendState.UNTRIED:
                continue
            fn = getattr(lib, name, None)
            if fn is None:
                continue
            try:
                fn.restype = None
                fn.argtypes = argtypes
                fn(*args)
            except MemoryError:
                raise  # never degrade a real allocation failure to "try next loader" (service_factory.py policy)
            except Exception as exc:  # noqa: BLE001 — try the next backend loader
                # Bucket A: loader failure silently degrades all later work to CPU.
                # The message is the whole diagnosis here: a ctypes load
                # failure names the DLL/so that could not be resolved, and
                # "OSError" on its own names nothing.
                logger.warning(
                    "ASR backend load: backend=%s result=failed exc=%s: %s",
                    name,
                    type(exc).__name__,
                    exc,
                )
                _GGML_BACKEND_STATES[name] = _BackendState.FAILED
                continue
            _GGML_BACKEND_STATES[name] = _BackendState.SUCCEEDED
            return
    except MemoryError:
        raise  # never degrade a real allocation failure to "fall back to CPU" (service_factory.py policy)
    except Exception as exc:  # noqa: BLE001 — a load failure must degrade to CPU/CT2, never abort
        # Bucket A: Vulkan backend setup failure silently degrades later work to CPU.
        for name, state in _GGML_BACKEND_STATES.items():
            if state is _BackendState.UNTRIED:
                _GGML_BACKEND_STATES[name] = _BackendState.FAILED
        logger.warning(
            "ASR backend load: backend=ggml-vulkan result=failed exc=%s: %s",
            type(exc).__name__,
            exc,
        )
        return


def whisper_cpp_available() -> bool:
    """Return True iff pywhispercpp is installed AND a ggml-vulkan lib is present.

    Pure check, no heavy import (``importlib.util.find_spec`` only) and never
    raises. The CPU-only wheel ships ggml/ggml-cpu but no ggml-vulkan, so this
    returns False there — the intended "no GPU backend" result.
    """
    try:
        if importlib.util.find_spec("pywhispercpp") is None:
            logger.debug("ASR backend probe: backend=whisper.cpp available=false")
            return False
        is_available = _find_ggml_vulkan_lib() is not None
        logger.debug("ASR backend probe: backend=whisper.cpp available=%s", is_available)
        return is_available
    except MemoryError:
        raise  # never degrade a real allocation failure to "not available" (service_factory.py policy)
    except Exception as exc:  # noqa: BLE001 — any failure means "not available"
        # Bucket B: an absent optional whisper.cpp backend is a normal fallback.
        logger.debug(
            "ASR backend probe: backend=whisper.cpp available=false exc=%s: %s",
            type(exc).__name__,
            exc,
        )
        return False


def get_whisper_cpp_model_cls():
    """Return ``pywhispercpp.model.Model`` (function-local import).

    Raises:
        ImportError: If pywhispercpp is not installed.
    """
    import pywhispercpp.model  # noqa: PLC0415  (intentional function-local import)

    return pywhispercpp.model.Model


# Per-process memoization for vulkan_device_count: the subprocess probe is
# computed once and cached. None means "not yet computed".
_VULKAN_DEVICE_COUNT: int | None = None
# Guards _VULKAN_DEVICE_COUNT against two threads racing the first probe (each
# would otherwise spawn its own subprocess before either write lands).
_VULKAN_DEVICE_COUNT_LOCK = threading.Lock()


def vulkan_device_count() -> int:
    """Return the number of Vulkan devices ggml sees, or 0 on ANY failure.

    Crash-safe and memoized per process. The count is probed in a *subprocess*
    (`anki_miner.services.asr._vulkan_probe`) because a broken Vulkan driver can
    C-abort uncatchably — running it in a child means such an abort kills only
    the child and we read a clean 0 here. Degrades to 0 on a nonzero exit, a
    timeout, a spawn failure, or unparseable stdout. Never raises.
    """
    global _VULKAN_DEVICE_COUNT
    if _VULKAN_DEVICE_COUNT is not None:
        return _VULKAN_DEVICE_COUNT

    with _VULKAN_DEVICE_COUNT_LOCK:
        if _VULKAN_DEVICE_COUNT is None:
            _VULKAN_DEVICE_COUNT = _probe_vulkan_device_count()
        return _VULKAN_DEVICE_COUNT


def _probe_vulkan_device_count() -> int:
    """Run the subprocess probe once and parse its integer stdout (0 on failure)."""
    return _child_device_count(_VULKAN_PROBE_OP, "anki_miner.services.asr._vulkan_probe", "ANKI_MINER_ASR_VULKAN_PROBE")


def _child_device_count(op: str, module: str, frozen_flag: str) -> int:
    """Run a device-count probe child and parse its integer stdout (0 on failure).

    *module* runs under ``-m`` from source; a frozen bundle re-invokes itself
    with *frozen_flag* set, which ``gui.app.main()`` routes into the same probe
    before any Qt init.
    """
    try:
        if getattr(sys, "frozen", False):
            # A frozen bundle re-invokes itself; app.main() routes the env var
            # into the probe before any Qt init.
            argv = [sys.executable]
            env = {**os.environ, frozen_flag: "1"}
        else:
            argv = [sys.executable, "-m", module]
            env = None
        log_command(logger, op, argv, timeout_s=_DEVICE_PROBE_TIMEOUT_S)
        started_at = time.monotonic()
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_DEVICE_PROBE_TIMEOUT_S,
            env=env,
            **no_window_kwargs(),
        )
        if proc.returncode != 0:
            # The child's stderr is the only place the missing loader, the
            # refused device or the driver version is ever named; "devices=0"
            # made every one of those read as "this machine has no GPU".
            log_command_result(
                logger,
                op,
                argv,
                returncode=proc.returncode,
                stderr_tail=tail_for_log(proc.stderr or ""),
                elapsed_s=time.monotonic() - started_at,
            )
            return 0
        count = int(proc.stdout.strip())
        logger.debug("%s: devices=%d", op, count)
        return count
    except MemoryError:
        raise  # never degrade a real allocation failure to "0 devices" (service_factory.py policy)
    except Exception as exc:  # noqa: BLE001 — timeout / spawn / parse failure all mean 0
        # Bucket B: an absent optional GPU accelerator is a normal fallback.
        # The tail rides along: a TimeoutExpired carries whatever the child had
        # already written, which is where a driver abort message lands.
        log_command_result(
            logger,
            op,
            argv,
            returncode=None,
            state=type(exc).__name__,
            stderr_tail=tail_for_log(_captured_stderr(exc)),
            elapsed_s=0.0,
        )
        logger.debug("%s: devices=0 exc=%s: %s", op, type(exc).__name__, exc)
        return 0
