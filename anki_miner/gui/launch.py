"""Standard-library bootstrap for the GUI application."""

from __future__ import annotations

import logging
import multiprocessing
import os
import sys
import tempfile
from pathlib import Path
from types import TracebackType
from typing import cast

TRUSTSTORE_INJECTED = False
_EARLY_EXCEPTHOOK_INSTALLED = False
APP_MUTEX_NAME = r"Local\AnkiMiner-15B09250-AC39-4792-A15A-B73BD8E218A1"
_APP_MUTEX_HANDLE: int | None = None

# The supervised ffsubsync child re-enters this same entry script (ffsubsync
# ships no __main__, and a frozen bundle has no interpreter to run one with),
# so the flag is answered here rather than in __main__.py: this module is what
# PyInstaller runs. Duplicated as a literal instead of imported, because
# importing the child module would drag the whole services package — Qt
# included — into every application boot; a test pins the two equal.
FFSUBSYNC_CHILD_FLAG = "--ffsubsync-child"

# First-argument words that hand the process to the command line
# (anki_miner.cli), for other tools driving an installed Anki Miner. Answered
# here for the same reason as the ffsubsync flag: this is the bundle's only entry
# script. A literal, not an import (the cli package pulls in services and Qt);
# a test pins it equal to anki_miner.cli.entry.COMMANDS.
CLI_COMMANDS = frozenset({"mine", "version", "--api"})

_CA_ENV_VARS = ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "CURL_CA_BUNDLE")
# Module + line number form an exact source coordinate against the version in
# the later session header. Thread name is present because threads now carry
# meaningful names: ``CancellableWorker.log_start`` renames each worker to its
# run context and ``main()`` names the GUI thread ``main``, so the field says
# which worker produced a line instead of the old ``Dummy-N`` noise.
# Milliseconds order records that share a second, which interleaved worker
# output otherwise leaves ambiguous.
_LOG_FORMAT = "%(asctime)s.%(msecs)03d %(levelname)-8s [%(threadName)s] %(name)s:%(lineno)d: %(message)s"
_LOG_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S"

# The supervised ffsubsync child's own file, beside the parent's log rather
# than inside it. ``diagnostics/bundle.py`` collects this name and its ``.1``
# backup; it duplicates the literal instead of importing this module, and a
# test pins the two equal.
CHILD_LOG_NAME = "anki_miner.child.log"

# The ``--api`` process's own log: it may run while the window owns
# anki_miner.log, so it never writes there. ``diagnostics/bundle.py`` collects
# it by the same duplicated literal.
API_LOG_NAME = "anki_miner.api.log"

# Thread name is useless here — every child line comes from its MainThread —
# so the pid takes that column instead: one sync run spawns a child per
# subtitle file and their lines interleave in this one file.
_CHILD_LOG_FORMAT = "%(asctime)s.%(msecs)03d %(levelname)-8s [pid %(process)d] %(name)s:%(lineno)d: %(message)s"

# The child writes a handful of lines per run. The ring is small because it
# exists only so a chatty dependency (ffsubsync's VAD stack under a third-party
# DEBUG logger) cannot fill the user's disk from a background sync.
_CHILD_LOG_MAX_BYTES = 1024 * 1024
_CHILD_LOG_BACKUP_COUNT = 1


# The Linux launcher shim (packaging/linux-launcher.sh) sits beside the frozen
# binary under this name in both packages: packaging/appimage/build-appimage.sh
# installs it as the AppRun target, packaging/nfpm.yaml into /opt/anki-miner/.
# It exports the marker before it execs the app. Both are literals for the same
# reason as the flags above, and a test pins them to the packaging files.
_LAUNCHER_NAME = "anki-miner-launcher"
_LAUNCHER_ENV = "ANKI_MINER_LAUNCHER"


# Mirrors ``config.paths.HOME_FALLBACK_REASON``, deliberately duplicated rather
# than imported: this module is the bootstrap and stays free of package imports
# (importing config here would drag Qt into every launch). Whichever of the two
# resolved the home first is the one that recorded a reason, so the session
# header reports either.
HOME_FALLBACK_REASON: str | None = None


def _default_anki_miner_home() -> Path:
    global HOME_FALLBACK_REASON
    try:
        return Path.home() / ".anki_miner"
    except Exception as exc:
        HOME_FALLBACK_REASON = f"{type(exc).__name__}: {exc}"
        return Path(tempfile.gettempdir()) / ".anki_miner"


def get_effective_log_path(fallback: Path) -> Path:
    """Return the path owned by the active Anki Miner sink, or *fallback*."""
    for handler in reversed(logging.getLogger().handlers):
        if not getattr(handler, "_anki_miner_sink", False):
            continue
        base_filename = getattr(handler, "baseFilename", None)
        if base_filename is not None:
            return Path(base_filename)
    return Path(fallback)


def _make_early_handler(log_path: Path) -> logging.FileHandler:
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(log_path, flags, 0o600)
    try:
        handler = logging.FileHandler(
            log_path,
            mode="a",
            encoding="utf-8",
            delay=True,
            errors="backslashreplace",
        )
        handler.stream = os.fdopen(fd, "a", encoding="utf-8", errors="backslashreplace")
    except Exception:
        os.close(fd)
        raise
    handler.setLevel(logging.WARNING)
    handler.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_LOG_DATE_FORMAT))
    handler._anki_miner_sink = True  # type: ignore[attr-defined]
    return handler


def _install_early_crash_sink() -> None:
    global _EARLY_EXCEPTHOOK_INSTALLED

    root = logging.getLogger()
    root.setLevel(logging.WARNING)

    sink = next(
        (handler for handler in root.handlers if getattr(handler, "_anki_miner_sink", False)),
        None,
    )
    if sink is None:
        requested_path: Path | None = None
        setup_error: BaseException | None = None
        try:
            home_value = os.environ.get("ANKI_MINER_HOME")
            home = Path(home_value) if home_value else _default_anki_miner_home()
            requested_path = home / "anki_miner.log"
            home.mkdir(parents=True, exist_ok=True)
            sink = _make_early_handler(requested_path)
        except Exception as exc:
            setup_error = exc
            fallback_path = Path(tempfile.gettempdir()) / "AnkiMiner-early-crash.log"
            try:
                sink = _make_early_handler(fallback_path)
            except Exception:
                return

        root.addHandler(sink)
        if setup_error is not None:
            logging.getLogger(__name__).warning(
                "Failed to open early log at %s; using temporary fallback",
                requested_path,
                exc_info=(type(setup_error), setup_error, setup_error.__traceback__),
            )

    if _EARLY_EXCEPTHOOK_INSTALLED:
        return

    previous_hook = sys.excepthook

    def _hook(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> None:
        try:
            logging.getLogger(__name__).critical(
                "Unhandled exception during early startup",
                exc_info=(exc_type, exc_value, exc_tb),
            )
        finally:
            previous_hook(exc_type, exc_value, exc_tb)

    sys.excepthook = _hook
    _EARLY_EXCEPTHOOK_INSTALLED = True


def _install_child_log_sink(
    file_name: str = CHILD_LOG_NAME,
    *,
    level: int = logging.WARNING,
    max_bytes: int = _CHILD_LOG_MAX_BYTES,
) -> None:
    """Give the supervised ffsubsync child a log sink of its own.

    The ``--api`` process uses the same sink under its own name
    (:data:`API_LOG_NAME`), at INFO and with a larger ring: its log is the only
    record of a run nobody watched.

    The child returns from ``main()`` before ``_install_early_crash_sink()``,
    so without this it logs nowhere: a child that dies before writing its JSON
    verdict leaves the parent reporting a sync that "did nothing" and no record
    of why.

    It gets a separate file, not the parent's. Two processes holding one
    ``RotatingFileHandler`` lose records at rollover — each renames the file the
    other still has open — and the child is spawned per subtitle file, so the
    collision is the normal case rather than the exotic one. The handler is
    deliberately not tagged ``_anki_miner_sink`` either: that flag names the
    file ``get_effective_log_path`` and the diagnostics bundle treat as *the*
    session log, and the child's file is evidence beside it, not a replacement.

    Every failure is swallowed. The child exists to run one sync; losing its
    log must never cost that.
    """
    try:
        root = logging.getLogger()
        if any(getattr(handler, "_anki_miner_child_sink", False) for handler in root.handlers):
            return

        # Deferred: ``logging.handlers`` drags socket/pickle/queue in, and the
        # parent boot walks this module without ever reaching here.
        from logging.handlers import RotatingFileHandler

        home_value = os.environ.get("ANKI_MINER_HOME")
        home = Path(home_value) if home_value else _default_anki_miner_home()
        home.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            home / file_name,
            maxBytes=max_bytes,
            backupCount=_CHILD_LOG_BACKUP_COUNT,
            encoding="utf-8",
            errors="backslashreplace",
            delay=True,
        )
        handler.setLevel(level)
        handler.setFormatter(logging.Formatter(_CHILD_LOG_FORMAT, datefmt=_LOG_DATE_FORMAT))
        handler._anki_miner_child_sink = True  # type: ignore[attr-defined]
        root.setLevel(level)
        root.addHandler(handler)

        from anki_miner.utils.log_hooks import install_process_log_hooks

        install_process_log_hooks()
    except Exception:  # noqa: BLE001 — bucket: child logging is optional, the sync it was spawned for is not
        # No sink could be attached, so this reaches ``logging.lastResort`` (stderr),
        # which the parent's supervised stderr tail records — the one place the
        # failure can still be seen.
        logging.getLogger(__name__).warning("Child log sink unavailable; continuing without one", exc_info=True)


def scrub_pyinstaller_env() -> None:
    """Give the process back the library path it was launched with (frozen only).

    Lives here, not in ``gui/app.py``, so the command line can run it without
    importing the window's code (perf: ~0.17 s per ``--api`` call). ``gui/app.py``
    keeps ``_scrub_pyinstaller_env`` as an alias of this function.
    """
    # PyInstaller's bootloader prepends _internal/ to LD_LIBRARY_PATH so
    # bundled libs load at startup. That value leaks into every subprocess
    # we spawn (yt-dlp, ffmpeg), where it shadows the host's newer OpenSSL
    # with our older bundled libcrypto and breaks system binaries linked
    # against OpenSSL >= 3.1. Restore the pre-launch value before anything
    # else runs.
    # https://pyinstaller.org/en/stable/runtime-information.html
    if not getattr(sys, "frozen", False):
        return
    for var in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
        orig = os.environ.pop(f"{var}_ORIG", None)
        if orig is not None:
            os.environ[var] = orig
        else:
            os.environ.pop(var, None)


def _create_windows_app_mutex() -> None:
    global _APP_MUTEX_HANDLE
    if not (sys.platform == "win32" and getattr(sys, "frozen", False)):
        return
    try:
        import ctypes
        from ctypes import wintypes

        create_mutex = ctypes.windll.kernel32.CreateMutexW
        create_mutex.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        create_mutex.restype = wintypes.HANDLE
        handle = create_mutex(None, False, APP_MUTEX_NAME)
        if not handle:
            raise OSError("CreateMutexW returned a null handle")
        # Keep the handle referenced for process lifetime so Windows does not close the mutex.
        _APP_MUTEX_HANDLE = handle
    except Exception:
        logging.getLogger(__name__).warning(
            "Failed to create Windows app mutex; continuing startup",
            exc_info=True,
        )


def _inject_system_truststore() -> None:
    """Verify HTTPS against the OS trust store in every frozen build.

    A bundle's OpenSSL looks for CA certificates under the build host's
    directory: Homebrew's ``/opt/homebrew/etc/openssl@3`` on macOS,
    ``/usr/lib/ssl`` on Linux. A Mac without Homebrew OpenSSL, or a
    non-Debian distro running the AppImage, has no certificates there, so
    every stdlib HTTPS call (the update check, the yt-dlp install) failed
    verification. ``requests`` was unaffected because it reads certifi.
    """
    global TRUSTSTORE_INJECTED
    TRUSTSTORE_INJECTED = False
    if not getattr(sys, "frozen", False):
        return
    if any(name in os.environ for name in _CA_ENV_VARS):
        return
    try:
        import truststore

        truststore.inject_into_ssl()
    except Exception:
        logging.getLogger(__name__).warning(
            "Failed to inject system trust store; continuing with default TLS verification",
            exc_info=True,
        )
        return
    TRUSTSTORE_INJECTED = True


def _reexec_via_launcher() -> None:
    """Restart a frozen Linux GUI through its launcher shim if it was started without it.

    The bundle ships the build host's libstdc++ on the bootloader's
    LD_LIBRARY_PATH. When Qt brings up GL, the host Mesa driver is loaded
    against that copy; a driver built for a newer libstdc++ cannot load, so
    Wayland reports "EGL not available" and X11 aborts with "Could not
    initialize GLX". The launcher preloads the host's newer runtime first, and
    only works when it is the thing that starts the app. Our own first-run
    menu entry, packager wrappers and manual runs all start ``AnkiMiner``
    directly, so the binary routes itself through the launcher instead.

    The marker is set before the exec, so a launcher that never exports it
    still cannot loop. A user can set it to skip this step.

    The child gets the pre-bootloader LD_LIBRARY_PATH back, the same restore
    ``gui/app.py`` ``_scrub_pyinstaller_env`` does: the launcher is bash, and
    with the bundle on the library path bash loads the bundled libreadline and
    dies before reaching the app. The child's bootloader would also record the
    polluted value as the original and leak the bundle into every subprocess.

    ``PYINSTALLER_RESET_ENVIRONMENT`` makes the child a new instance. Since
    PyInstaller 6.9 a process running the same executable is otherwise taken
    for a worker of this one and skips its library-path setup, and bundled
    libraries such as libxcb-cursor no longer resolve: the X11 plugin fails to
    load.

    A failed exec changes nothing, and the app starts as it always did.
    """
    if sys.platform != "linux" or not getattr(sys, "frozen", False) or os.environ.get(_LAUNCHER_ENV):
        return
    launcher = Path(sys.executable).resolve().with_name(_LAUNCHER_NAME)
    if not os.access(launcher, os.X_OK):
        return
    env = dict(os.environ)
    env[_LAUNCHER_ENV] = "1"
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    original = env.pop("LD_LIBRARY_PATH_ORIG", None)
    if original is not None:
        env["LD_LIBRARY_PATH"] = original
    else:
        env.pop("LD_LIBRARY_PATH", None)
    try:
        os.execve(launcher, [str(launcher), *sys.argv[1:]], env)
    except OSError:
        return


def main() -> int:
    """Install early recovery, then hand control to the full GUI application."""
    # A frozen bundle has no interpreter, so multiprocessing's helper processes
    # re-run this executable: macOS defaults to ``spawn``, and the first tqdm
    # lock (a Whisper download) starts the resource tracker that way.
    # PyInstaller's freeze_support() runs the helper and exits; without it the
    # helper boots a second GUI. A no-op outside a frozen bundle. Called through
    # the module because PyInstaller's runtime hook replaces the attribute.
    multiprocessing.freeze_support()

    # Next, before the crash sink, the Windows app mutex and the instance
    # lock: the child is a headless one-shot worker for the application that
    # spawned it and must neither boot a second GUI nor contend for the
    # parent's single-instance guards.
    if len(sys.argv) > 1 and sys.argv[1] == FFSUBSYNC_CHILD_FLAG:
        _install_child_log_sink()
        from anki_miner.services.sync_engines._ffsubsync_child import main as ffsubsync_child_main

        return ffsubsync_child_main(sys.argv[2:])

    # A command-line run owns its own boot (mutex, truststore, log sink after
    # the lock) in anki_miner.cli.entry, shared with the pip console script; it
    # must not install the GUI's early crash sink or import the GUI app here.
    if len(sys.argv) > 1 and sys.argv[1] in CLI_COMMANDS:
        from anki_miner.cli import main as cli_main

        return cli_main(sys.argv[1:])

    # Only the GUI brings up GL, so only the GUI path needs the launcher. Before
    # the crash sink: an exec here replaces this process outright.
    _reexec_via_launcher()

    _install_early_crash_sink()
    _create_windows_app_mutex()
    _inject_system_truststore()

    from anki_miner.gui.app import main as app_main

    return cast(int, app_main())


if __name__ == "__main__":
    sys.modules.setdefault("anki_miner.gui.launch", sys.modules[__name__])
    raise SystemExit(main())
