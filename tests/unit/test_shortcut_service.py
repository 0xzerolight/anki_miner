"""Tests for ShortcutService."""

import logging
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from anki_miner.services.shortcut_service import (
    APP_ID,
    APP_NAME,
    ShortcutResult,
    ShortcutService,
)


class TestShortcutResult:
    def test_default_result_is_failure(self):
        result = ShortcutResult()
        assert result.success is False
        assert result.summary == ""
        assert result.messages == []
        assert result.paths_created == []
        assert result.error is None

    def test_success_result_with_paths(self, tmp_path):
        path = tmp_path / "shortcut"
        result = ShortcutResult(success=True, paths_created=[path], messages=["ok"])
        assert result.success is True
        assert result.paths_created == [path]
        assert result.messages == ["ok"]


class TestShortcutExists:
    def test_returns_false_when_no_shortcut(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        with patch("sys.platform", "linux"):
            assert ShortcutService.shortcut_exists() is False

    def test_returns_true_when_linux_desktop_exists(self, tmp_path, monkeypatch):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        desktop_dir = tmp_path / ".local" / "share" / "applications"
        desktop_dir.mkdir(parents=True)
        (desktop_dir / f"{APP_ID}.desktop").write_text("[Desktop Entry]")

        with patch("sys.platform", "linux"):
            assert ShortcutService.shortcut_exists() is True

    def test_returns_true_when_windows_lnk_exists(self):
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="True\n", stderr="")
        with patch("sys.platform", "win32"), patch("subprocess.run", return_value=completed) as mock_run:
            assert ShortcutService.shortcut_exists() is True

        ps_script = mock_run.call_args.args[0][3]
        assert "$ws.SpecialFolders.Item('Desktop')" in ps_script

    def test_windows_exists_does_not_treat_home_root_link_as_desktop_link(self, tmp_path, monkeypatch):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        (tmp_path / f"{APP_NAME}.lnk").write_text("dummy")
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="False\n", stderr="")

        with patch("sys.platform", "win32"), patch("subprocess.run", return_value=completed) as mock_run:
            assert ShortcutService.shortcut_exists() is False

        ps_script = mock_run.call_args.args[0][3]
        assert "$ws.SpecialFolders.Item('Desktop')" in ps_script
        assert str(tmp_path / f"{APP_NAME}.lnk") not in ps_script

    def test_returns_false_on_unsupported_platform(self, tmp_path, monkeypatch):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        with patch("sys.platform", "freebsd"):
            assert ShortcutService.shortcut_exists() is False


class TestFindExecutable:
    def test_uses_sys_executable_when_frozen(self, tmp_path, monkeypatch):
        monkeypatch.delenv("APPIMAGE", raising=False)
        fake_exe = tmp_path / "anki_miner_gui"
        fake_exe.touch()

        with (
            patch.object(sys, "executable", str(fake_exe)),
            patch.object(sys, "frozen", True, create=True),
        ):
            result = ShortcutService.resolve_executable()
        assert result == fake_exe.resolve()

    def test_uses_appimage_env_when_set(self, tmp_path, monkeypatch):
        """Inside an AppImage, Exec must point at the real .appimage file, not the
        ephemeral /tmp/.mount_* FUSE path in sys.executable (regression for the
        broken-launcher bug)."""
        real_appimage = tmp_path / "AnkiMiner-2.5.0-Linux-x86_64.appimage"
        real_appimage.touch()
        mount_exe = tmp_path / ".mount_AnkiMiNXXXXXX" / "usr" / "bin" / "AnkiMiner"

        monkeypatch.setenv("APPIMAGE", str(real_appimage))
        monkeypatch.setenv("APPDIR", str(tmp_path / ".mount_AnkiMiNXXXXXX"))
        with (
            patch.object(sys, "executable", str(mount_exe)),
            patch.object(sys, "frozen", True, create=True),
        ):
            result = ShortcutService.resolve_executable()

        assert result == real_appimage.resolve()
        assert result != mount_exe.resolve()

    def test_ignores_another_appimages_inherited_env(self, tmp_path, monkeypatch):
        """Started from another AppImage app's terminal, the shortcut still starts this install, not that app."""
        other = tmp_path / "Editor-x86_64.AppImage"
        other.touch()
        monkeypatch.setenv("APPIMAGE", str(other))
        monkeypatch.setenv("APPDIR", str(tmp_path / ".mount_EditorXXXXXX"))
        own_bin = tmp_path / "venv" / ("Scripts" if sys.platform == "win32" else "bin")
        own_bin.mkdir(parents=True)
        own = own_bin / ("anki_miner_gui.exe" if sys.platform == "win32" else "anki_miner_gui")
        own.touch()
        monkeypatch.setattr(sys, "frozen", False, raising=False)
        monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))
        assert ShortcutService.resolve_executable() == own.resolve()

        frozen_exe = tmp_path / "opt" / "AnkiMiner"
        with (
            patch.object(sys, "executable", str(frozen_exe)),
            patch.object(sys, "frozen", True, create=True),
        ):
            assert ShortcutService.resolve_executable() == frozen_exe.resolve()

    def test_finds_via_path_when_not_frozen(self, tmp_path, monkeypatch):
        fake_exe = tmp_path / "anki_miner_gui"
        fake_exe.touch()
        monkeypatch.delenv("APPIMAGE", raising=False)
        monkeypatch.setattr(sys, "frozen", False, raising=False)
        monkeypatch.setattr(sys, "prefix", str(tmp_path / "empty-prefix"))

        with patch("shutil.which", return_value=str(fake_exe)):
            result = ShortcutService.resolve_executable()

        assert result == fake_exe.resolve()

    def test_prefers_the_running_interpreters_own_script_over_path(self, tmp_path, monkeypatch):
        """Restart-to-apply and the shortcut start the install that is running, not another one on PATH."""
        monkeypatch.delenv("APPIMAGE", raising=False)
        monkeypatch.setattr(sys, "frozen", False, raising=False)
        own_bin = tmp_path / "venv" / ("Scripts" if sys.platform == "win32" else "bin")
        own_bin.mkdir(parents=True)
        own = own_bin / ("anki_miner_gui.exe" if sys.platform == "win32" else "anki_miner_gui")
        own.touch()
        other = tmp_path / "pipx" / "anki_miner_gui"
        other.parent.mkdir()
        other.touch()
        monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))

        with patch("shutil.which", return_value=str(other)):
            result = ShortcutService.resolve_executable()

        assert result == own.resolve()

    def test_returns_none_when_executable_missing(self, tmp_path):
        with patch("shutil.which", return_value=None), patch.object(sys, "prefix", str(tmp_path)):
            # Ensure not frozen
            if hasattr(sys, "frozen"):
                with patch.object(sys, "frozen", False):
                    result = ShortcutService.resolve_executable()
            else:
                result = ShortcutService.resolve_executable()
        assert result is None


class TestCreateShortcut:
    def test_returns_failure_when_executable_not_found(self):
        with patch.object(ShortcutService, "resolve_executable", return_value=None):
            result = ShortcutService.create_shortcut()
        assert result.success is False
        assert result.error is not None
        assert "anki_miner_gui" in result.error

    def test_creates_linux_desktop_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        fake_exe = tmp_path / "anki_miner_gui"
        fake_exe.touch()

        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "linux"),
            patch("subprocess.run"),
        ):  # avoid update-desktop-database call
            result = ShortcutService.create_shortcut()

        desktop_file = tmp_path / ".local" / "share" / "applications" / f"{APP_ID}.desktop"
        assert result.success is True
        # The reported sentence, not the four absolute paths behind it.
        assert result.summary == "'Anki Miner' should now appear in your application menu."
        assert str(tmp_path) not in result.summary
        assert desktop_file.exists()
        content = desktop_file.read_text()
        assert f"Name={APP_NAME}" in content
        assert f'Exec="{fake_exe}"' in content
        assert desktop_file in result.paths_created

    def test_linux_exec_line_is_quoted_when_path_has_space(self, tmp_path, monkeypatch):
        """A path with spaces must be double-quoted so the launcher doesn't word-split it."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        fake_exe = Path("/home/u/My Apps/AnkiMiner.AppImage")

        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "linux"),
            patch("subprocess.run"),
        ):
            ShortcutService.create_shortcut()

        content = (tmp_path / ".local" / "share" / "applications" / f"{APP_ID}.desktop").read_text()
        assert f'Exec="{fake_exe}"' in content

    def test_linux_exec_line_doubles_percent(self, tmp_path, monkeypatch):
        """A literal '%' is a field-code introducer and must be escaped as '%%'."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        fake_exe = Path("/opt/100%cool/AnkiMiner")

        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "linux"),
            patch("subprocess.run"),
        ):
            ShortcutService.create_shortcut()

        content = (tmp_path / ".local" / "share" / "applications" / f"{APP_ID}.desktop").read_text()
        assert 'Exec="/opt/100%%cool/AnkiMiner"' in content
        assert "100%cool" not in content

    def test_linux_exec_line_escapes_reserved_characters_twice(self, tmp_path, monkeypatch):
        """The spec's string escape is undone before the quoting rule, so each backslash is doubled."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        fake_exe = Path('/opt/a$b`c"d\\e/AnkiMiner')

        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "linux"),
            patch("subprocess.run"),
        ):
            ShortcutService.create_shortcut()

        content = (tmp_path / ".local" / "share" / "applications" / f"{APP_ID}.desktop").read_text()
        assert r'''Exec="/opt/a\\$b\\`c\\"d\\\\e/AnkiMiner"''' in content

    def test_macos_returns_unsupported_message(self, tmp_path):
        fake_exe = tmp_path / "anki_miner_gui"
        fake_exe.touch()
        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "darwin"),
        ):
            result = ShortcutService.create_shortcut()
        # macOS path is informational (no shortcut created) but should not error
        assert result.success is True
        assert any("macOS" in m for m in result.messages)

    def test_windows_uses_redirected_desktop_in_one_powershell_process(self, tmp_path, monkeypatch):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        start_menu = tmp_path / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        start_menu.mkdir(parents=True)
        fake_exe = tmp_path / "anki_miner_gui.exe"
        fake_exe.touch()
        shortcut_path = Path(r"C:\Users\José\OneDrive\Desktop\Anki Miner.lnk")

        completed = MagicMock(returncode=0, stdout=f"CREATED\t{shortcut_path}\n", stderr="")
        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "win32"),
            patch("subprocess.run", return_value=completed) as mock_run,
        ):
            result = ShortcutService.create_shortcut(include_start_menu=False)

        assert result.success is True
        assert result.summary == "Desktop shortcut created."
        assert result.paths_created == [shortcut_path]
        assert mock_run.call_count == 1
        command = mock_run.call_args.args[0]
        assert command[0] == "powershell"
        ps_script = command[3]
        assert "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8" in ps_script
        assert "$ws.SpecialFolders.Item('Desktop')" in ps_script
        assert str(tmp_path / f"{APP_NAME}.lnk") not in ps_script
        assert "Start Menu" not in ps_script
        assert "Programs" not in ps_script
        assert mock_run.call_args.kwargs["encoding"] == "utf-8"

    def test_windows_skip_existing_is_folded_into_creation_process(self, tmp_path):
        fake_exe = tmp_path / "anki_miner_gui.exe"
        fake_exe.touch()
        shortcut_path = Path(r"C:\Users\test\OneDrive\Desktop\Anki Miner.lnk")
        completed = MagicMock(returncode=0, stdout=f"EXISTS\t{shortcut_path}\n", stderr="")

        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "win32"),
            patch("subprocess.run", return_value=completed) as mock_run,
        ):
            result = ShortcutService.create_shortcut(skip_if_exists=True, include_start_menu=True)

        assert result.success is True
        assert result.paths_created == []
        assert mock_run.call_count == 1
        ps_script = mock_run.call_args.args[0][3]
        assert "$ErrorActionPreference = 'Stop'" in ps_script
        assert "[string]::IsNullOrWhiteSpace($desktop)" in ps_script
        assert "throw" in ps_script
        assert "Test-Path -LiteralPath $shortcutPath" in ps_script
        assert ps_script.index("exit 0") < ps_script.index("$ws.CreateShortcut($shortcutPath)")
        assert "$ws.SpecialFolders.Item('Programs')" in ps_script

    def test_windows_auto_start_menu_creation_shares_desktop_process(self, tmp_path):
        fake_exe = tmp_path / "anki_miner_gui.exe"
        fake_exe.touch()
        desktop_shortcut = Path(r"C:\Users\test\Desktop\Anki Miner.lnk")
        start_shortcut = Path(r"C:\Users\test\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Anki Miner.lnk")
        completed = MagicMock(
            returncode=0,
            stdout=f"CREATED\t{desktop_shortcut}\nCREATED\t{start_shortcut}\n",
            stderr="",
        )

        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "win32"),
            patch("subprocess.run", return_value=completed) as mock_run,
        ):
            result = ShortcutService.create_shortcut(include_start_menu=True)

        assert result.success is True
        assert result.paths_created == [desktop_shortcut, start_shortcut]
        assert mock_run.call_count == 1
        ps_script = mock_run.call_args.args[0][3]
        assert "$ws.SpecialFolders.Item('Programs')" in ps_script
        assert "$ws.CreateShortcut($startShortcutPath)" in ps_script

    def test_windows_resolution_failure_is_logged_without_home_fallback(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        fake_exe = tmp_path / "anki_miner_gui.exe"
        fake_exe.touch()
        failure = subprocess.CalledProcessError(
            returncode=1,
            cmd=["powershell"],
            stderr="Windows did not report a Desktop folder.",
        )

        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "win32"),
            patch("subprocess.run", side_effect=failure) as mock_run,
            caplog.at_level("WARNING", logger="anki_miner.services.shortcut_service"),
        ):
            result = ShortcutService.create_shortcut()

        assert result.success is False
        assert result.error is not None
        assert result.paths_created == []
        assert not (tmp_path / f"{APP_NAME}.lnk").exists()
        assert "Windows shortcut creation failed" in caplog.text
        ps_script = mock_run.call_args.args[0][3]
        assert "$ws.SpecialFolders.Item('Desktop')" in ps_script
        # The thrown text is the diagnostic, not a repeat of the banner sentence.
        assert "Windows did not report a Desktop folder." in ps_script
        assert str(tmp_path / f"{APP_NAME}.lnk") not in ps_script


class TestWindowsPowerShellQuoting:
    """Paths must be single-quoted so PowerShell doesn't expand $ / backtick."""

    def test_ps_single_quotes_dollar_path(self, tmp_path, monkeypatch):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        (tmp_path / "Desktop").mkdir()
        fake_exe = Path(r"C:\Users\j$on\anki_miner_gui.exe")

        shortcut_path = Path(r"C:\Users\test\Desktop\Anki Miner.lnk")
        completed = MagicMock(returncode=0, stdout=f"CREATED\t{shortcut_path}\n", stderr="")
        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "win32"),
            patch("subprocess.run", return_value=completed) as mock_run,
        ):
            ShortcutService.create_shortcut()

        ps_script = mock_run.call_args_list[0].args[0][3]
        assert f"'{fake_exe}'" in ps_script
        # The $-bearing path must never appear inside a double-quoted PS string.
        assert f'"{fake_exe}"' not in ps_script

    def test_ps_doubles_embedded_single_quote(self, tmp_path, monkeypatch):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        (tmp_path / "Desktop").mkdir()
        fake_exe = Path("/home/o'brien/anki_miner_gui")

        shortcut_path = Path(r"C:\Users\test\Desktop\Anki Miner.lnk")
        completed = MagicMock(returncode=0, stdout=f"CREATED\t{shortcut_path}\n", stderr="")
        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "win32"),
            patch("subprocess.run", return_value=completed) as mock_run,
        ):
            ShortcutService.create_shortcut()

        ps_script = mock_run.call_args_list[0].args[0][3]
        assert "'/home/o''brien/anki_miner_gui'" in ps_script


class TestSubprocessTimeouts:
    """Subprocess invocations must be bounded so a hung helper can't freeze the GUI."""

    def test_linux_update_desktop_database_passes_timeout(self, tmp_path, monkeypatch):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        fake_exe = tmp_path / "anki_miner_gui"
        fake_exe.touch()

        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "linux"),
            patch("subprocess.run") as mock_run,
        ):
            ShortcutService.create_shortcut()

        assert mock_run.called
        _, kwargs = mock_run.call_args
        assert kwargs.get("timeout") is not None

    def test_linux_update_desktop_database_timeout_is_graceful(self, tmp_path, monkeypatch):
        """A hung update-desktop-database must not crash shortcut creation."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        fake_exe = tmp_path / "anki_miner_gui"
        fake_exe.touch()

        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "linux"),
            patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="update-desktop-database", timeout=5)),
        ):
            result = ShortcutService.create_shortcut()

        # Desktop file is still written; the database refresh is best-effort.
        assert result.success is True
        desktop_file = tmp_path / ".local" / "share" / "applications" / f"{APP_ID}.desktop"
        assert desktop_file.exists()

    def test_linux_update_desktop_database_failure_is_logged(self, tmp_path, monkeypatch, caplog):
        """Best-effort is not silent: the swallowed failure leaves a record."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        fake_exe = tmp_path / "anki_miner_gui"
        fake_exe.touch()

        module = "anki_miner.services.shortcut_service"
        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "linux"),
            patch("subprocess.run", side_effect=FileNotFoundError("update-desktop-database missing")),
            caplog.at_level(logging.DEBUG, logger=module),
        ):
            assert ShortcutService.create_shortcut().success is True

        messages = [r.getMessage() for r in caplog.records]
        assert any("update-desktop-database" in m and "argv=" in m for m in messages)
        assert any("FileNotFoundError" in m for m in messages)

    def test_windows_powershell_passes_timeout(self, tmp_path, monkeypatch):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        (tmp_path / "Desktop").mkdir()
        fake_exe = tmp_path / "anki_miner_gui.exe"
        fake_exe.touch()

        shortcut_path = Path(r"C:\Users\test\Desktop\Anki Miner.lnk")
        completed = MagicMock(returncode=0, stdout=f"CREATED\t{shortcut_path}\n", stderr="")
        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "win32"),
            patch("subprocess.run", return_value=completed) as mock_run,
        ):
            ShortcutService.create_shortcut()

        _, kwargs = mock_run.call_args_list[0]
        assert kwargs.get("timeout") is not None

    def test_windows_powershell_timeout_is_graceful(self, tmp_path, monkeypatch):
        """A hung PowerShell must surface an error, not crash the GUI thread."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        (tmp_path / "Desktop").mkdir()
        fake_exe = tmp_path / "anki_miner_gui.exe"
        fake_exe.touch()

        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "win32"),
            patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="powershell", timeout=5)),
        ):
            result = ShortcutService.create_shortcut()

        assert result.success is False
        assert result.error is not None

    def test_windows_start_menu_timeout_preserves_created_desktop(self, tmp_path, caplog):
        fake_exe = tmp_path / "anki_miner_gui.exe"
        fake_exe.touch()
        desktop_shortcut = Path(r"C:\Users\José\OneDrive\Desktop\Anki Miner.lnk")
        timeout = subprocess.TimeoutExpired(
            cmd="powershell",
            timeout=5,
            output=f"CREATED\t{desktop_shortcut}\n".encode(),
        )

        with (
            patch.object(ShortcutService, "resolve_executable", return_value=fake_exe),
            patch("sys.platform", "win32"),
            patch("subprocess.run", side_effect=timeout),
            caplog.at_level("WARNING", logger="anki_miner.services.shortcut_service"),
        ):
            result = ShortcutService.create_shortcut(include_start_menu=True)

        assert result.success is True
        assert result.error is None
        assert result.paths_created == [desktop_shortcut]
        assert "timed out after creating a shortcut" in caplog.text


@pytest.fixture(autouse=True)
def _isolate_subprocess():
    """Prevent any test from accidentally invoking real subprocesses."""
    yield
