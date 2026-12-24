"""Tests for :meth:`MainWindow._on_update_check_result` banner handling.

Pins the update-banner branches and the singleton-reuse invariant (read the
comment at ``main_window.py:_on_update_check_result``): the banner is created
*once* and reused via ``update_info()`` on every subsequent check — never
reconstructed (tearing it down would race in-flight Qt callbacks).

Config-propagation on skip is already covered in
``test_main_window_config_propagation.py``; here we only assert the banner-hide
side effect of ``_on_skip_update_requested``.

Builds a real ``MainWindow`` with heavy startup side effects patched out, like
``test_main_window_config_propagation``.
"""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest

from anki_miner import __version__
from anki_miner.gui.widgets.dialogs.system_health_window import HEALTH_OK, HEALTH_UNKNOWN
from anki_miner.gui.workers.update_worker import UpdateWorkerThread
from anki_miner.services.update_checker import UpdateChecker, UpdateInfo


@pytest.fixture
def main_window(patch_heavy_init, test_config, qtbot):
    """Build a MainWindow without side-effect-heavy startup behaviour."""
    patch_heavy_init(test_config)
    from anki_miner.gui.main_window import MainWindow

    window = MainWindow()
    qtbot.addWidget(window)
    yield window
    window.deleteLater()


def _info(version: str = "9.9.9") -> UpdateInfo:
    return UpdateInfo(
        version=version,
        release_page_url="https://example.com/releases/tag/v9.9.9",
        asset_url="https://example.com/anki-miner.deb",
        release_notes="notes",
    )


# ---------------------------------------------------------------------------
# Non-update payloads short-circuit
# ---------------------------------------------------------------------------


def test_none_result_creates_no_banner(main_window):
    """A verified no-update payload builds no banner."""
    with patch("anki_miner.gui.widgets.update_banner.UpdateBanner") as banner_cls:
        main_window._on_update_check_result(None)

    banner_cls.assert_not_called()
    assert main_window._update_banner is None


def test_non_update_info_object_creates_no_banner(main_window):
    """Any non-UpdateInfo object is ignored (isinstance guard)."""
    with patch("anki_miner.gui.widgets.update_banner.UpdateBanner") as banner_cls:
        main_window._on_update_check_result(object())

    banner_cls.assert_not_called()
    assert main_window._update_banner is None


def test_only_verified_no_update_records_healthy_state(main_window, monkeypatch):
    main_window._on_update_check_result(None)

    verified = main_window._health_report.get("app.updates")
    assert verified.state == HEALTH_OK
    assert verified.checked_at is not None

    monkeypatch.setattr(
        "anki_miner.services.update_checker.urllib.request.urlopen",
        MagicMock(side_effect=OSError("network down")),
    )
    worker = UpdateWorkerThread(UpdateChecker("2.0.4"))
    payloads: list[object] = []
    errors: list[str] = []
    worker.result_ready.connect(payloads.append)
    worker.error.connect(errors.append)
    worker.run()

    assert errors
    assert len(payloads) == 1
    assert payloads[0] is not None
    main_window._on_update_check_result(payloads[0])

    failed = main_window._health_report.get("app.updates")
    assert failed.state == HEALTH_UNKNOWN


def test_skipped_version_creates_no_banner(main_window):
    """An update the user chose to skip must not surface a banner."""
    main_window.config = replace(main_window.config, skipped_update_version="9.9.9")

    with patch("anki_miner.gui.widgets.update_banner.UpdateBanner") as banner_cls:
        main_window._on_update_check_result(_info("9.9.9"))

    banner_cls.assert_not_called()
    assert main_window._update_banner is None


def test_different_version_still_shows_when_other_skipped(main_window):
    """Skipping 1.0.0 must not suppress a banner for a different version."""
    main_window.config = replace(main_window.config, skipped_update_version="1.0.0")

    with (
        patch("anki_miner.gui.widgets.update_banner.UpdateBanner") as banner_cls,
        patch.object(main_window.central_layout, "insertWidget"),
    ):
        banner_cls.return_value = MagicMock(name="banner")
        main_window._on_update_check_result(_info("9.9.9"))

    banner_cls.assert_called_once()


# ---------------------------------------------------------------------------
# Help -> Check for Updates reports its answer
# ---------------------------------------------------------------------------


def test_the_manual_check_reports_up_to_date(main_window):
    """The menu item used to do nothing visible when there was no update."""
    main_window._check_for_updates_manual()
    main_window._on_update_check_result(None)

    assert main_window.status_bar.operation_label.text() == f"Up to date ({__version__})"


def test_the_manual_check_reports_a_failure(main_window):
    main_window._check_for_updates_manual()
    main_window._on_update_check_result(RuntimeError("no network"))

    assert main_window.status_bar.operation_label.text() == "The update check failed; try again later."


def test_the_manual_check_reports_a_skipped_version(main_window):
    """A skipped version shows no banner, so the line is the only answer."""
    main_window.config = replace(main_window.config, skipped_update_version="9.9.9")

    main_window._check_for_updates_manual()
    with patch("anki_miner.gui.widgets.update_banner.UpdateBanner") as banner_cls:
        main_window._on_update_check_result(_info("9.9.9"))

    banner_cls.assert_not_called()
    assert main_window.status_bar.operation_label.text() == "Version 9.9.9 is available."


def test_the_boot_check_stays_silent(main_window):
    """Nobody asked the startup check anything, so it says nothing."""
    main_window._check_for_updates()
    idle = main_window.status_bar.operation_label.text()
    main_window._on_update_check_result(None)

    assert main_window.status_bar.operation_label.text() == idle


# ---------------------------------------------------------------------------
# First result builds + wires + inserts the banner
# ---------------------------------------------------------------------------


def test_first_result_constructs_inserts_and_wires_skip(main_window):
    info = _info("9.9.9")
    fake_banner = MagicMock(name="banner")

    with (
        patch("anki_miner.gui.widgets.update_banner.UpdateBanner", return_value=fake_banner) as banner_cls,
        patch.object(main_window.central_layout, "insertWidget") as insert,
    ):
        main_window._on_update_check_result(info)

    banner_cls.assert_called_once_with(info, main_window)
    # After the screen-issue banner: a release announcement never outranks a system problem (D24).
    insert.assert_called_once_with(1, fake_banner)
    # Skip signal wired to the handler.
    fake_banner.skip_requested.connect.assert_called_once_with(main_window._on_skip_update_requested)
    assert main_window._update_banner is fake_banner


# ---------------------------------------------------------------------------
# Singleton-reuse invariant: second result reuses, never reconstructs
# ---------------------------------------------------------------------------


def test_second_result_reuses_singleton_not_reconstructed(main_window):
    """The banner is built once; a later check updates it in place."""
    first_info = _info("9.9.0")
    second_info = _info("9.9.9")
    fake_banner = MagicMock(name="banner")

    with (
        patch("anki_miner.gui.widgets.update_banner.UpdateBanner", return_value=fake_banner) as banner_cls,
        patch.object(main_window.central_layout, "insertWidget"),
    ):
        main_window._on_update_check_result(first_info)
        main_window._on_update_check_result(second_info)

    # Constructed exactly once across two results.
    banner_cls.assert_called_once()
    # Second result refreshed the existing instance and re-showed it ...
    fake_banner.update_info.assert_called_once_with(second_info)
    fake_banner.setVisible.assert_called_once_with(True)
    # ... and never re-inserted / re-wired.
    assert fake_banner.skip_requested.connect.call_count == 1
    assert main_window._update_banner is fake_banner


# ---------------------------------------------------------------------------
# Skip hides (never destroys) the banner
# ---------------------------------------------------------------------------


def test_skip_hides_banner_without_destroying_it(main_window):
    """_on_skip_update_requested hides the singleton; it is not torn down."""
    fake_banner = MagicMock(name="banner")
    main_window._update_banner = fake_banner

    main_window._on_skip_update_requested("9.9.9")

    fake_banner.setVisible.assert_called_once_with(False)
    # The singleton reference is retained for reuse on the next check.
    assert main_window._update_banner is fake_banner
    fake_banner.deleteLater.assert_not_called()


def test_skip_with_no_banner_is_noop(main_window):
    """Skip is safe when no banner was ever shown (defensive None guard)."""
    assert main_window._update_banner is None
    # Must not raise.
    main_window._on_skip_update_requested("9.9.9")
    assert main_window._update_banner is None


def test_a_check_drops_stopped_downloads_of_other_versions_unless_one_runs(main_window, monkeypatch):
    from anki_miner.gui import main_window as mw_module

    dropped: list[object] = []
    monkeypatch.setattr("anki_miner.services.app_updater.drop_stale_partials", dropped.append)

    main_window._on_update_check_result(None)
    main_window._on_update_check_result(RuntimeError("no network"))
    assert dropped == [None]

    monkeypatch.setattr(mw_module, "still_running", lambda _worker: True)
    main_window._on_update_check_result(None)
    assert dropped == [None]


def test_the_banner_gets_one_app_update_controller(main_window):
    from anki_miner.gui.controllers.app_update_controller import AppUpdateController

    main_window._on_update_check_result(_info("9.9.9"))
    controller = main_window._app_update
    main_window._on_update_check_result(_info("9.9.10"))

    assert isinstance(controller, AppUpdateController)
    assert main_window._app_update is controller


# ---------------------------------------------------------------------------
# The one-time JMdict conversion replaces its own progress line
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "expected"),
    [("no element found", "The JMdict dictionary could not be prepared."), ("", "Ready")],
)
def test_an_unfinished_jmdict_migration_ends_its_status_line(main_window, error, expected):
    main_window.status_bar.set_operation("Preparing the JMdict dictionary…", "info", transient=False)

    main_window.background_tasks.jmdict_migration_unfinished.emit(error)

    assert main_window.status_bar.operation_label.text() == expected
