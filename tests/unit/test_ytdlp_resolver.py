"""Tests for the yt-dlp binary runtime resolver."""

import dataclasses
import hashlib
import logging
import os
import shutil
import threading
import time
from pathlib import Path

import pytest

from anki_miner.config import AnkiMinerConfig
from anki_miner.utils import ytdlp_resolver
from anki_miner.utils.ytdlp_resolver import (
    resolve_ytdlp,
    ytdlp_binary_name,
    ytdlp_download_dir,
    ytdlp_generation_lock,
)


@pytest.fixture
def base_config(tmp_path):
    return AnkiMinerConfig(media_temp_folder=tmp_path / "temp_media")


@pytest.fixture(autouse=True)
def no_path_ytdlp(monkeypatch, no_sibling_ytdlp):
    """Keep non-PATH resolver tiers deterministic on developer machines.

    Patching ``shutil.which`` alone is not sufficient: the interpreter-sibling tier
    never consults PATH, and ``.venv/bin/yt-dlp`` exists wherever the project is
    installed, so ``no_sibling_ytdlp`` (tests/conftest.py) is pulled in too.
    """
    monkeypatch.setattr(shutil, "which", lambda name: None)


def _make_executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def _write_receipt(path):
    receipt = path.with_name(f"{path.name}.verified")
    receipt.write_text(hashlib.sha256(path.read_bytes()).hexdigest())
    return receipt


class TestBinaryName:
    def test_linux_name(self, monkeypatch):
        monkeypatch.setattr(ytdlp_resolver.sys, "platform", "linux")
        assert ytdlp_binary_name() == "yt-dlp"

    def test_macos_name(self, monkeypatch):
        monkeypatch.setattr(ytdlp_resolver.sys, "platform", "darwin")
        assert ytdlp_binary_name() == "yt-dlp"

    def test_windows_name(self, monkeypatch):
        monkeypatch.setattr(ytdlp_resolver.sys, "platform", "win32")
        assert ytdlp_binary_name() == "yt-dlp.exe"


class TestDownloadDir:
    def test_is_home_bin(self, monkeypatch, tmp_path):
        # ytdlp_download_dir reads ANKI_MINER_HOME at call time.
        monkeypatch.setattr(ytdlp_resolver.paths, "ANKI_MINER_HOME", tmp_path)
        assert ytdlp_download_dir() == tmp_path / "bin"


class TestResolveYtdlp:
    def test_default_returns_bare_literal(self, base_config, monkeypatch):
        # No override, not frozen, no downloaded copy -> bare "yt-dlp".
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        assert resolve_ytdlp(base_config) == "yt-dlp"

    def test_config_override_wins_when_file_exists(self, base_config, tmp_path):
        binary = _make_executable(tmp_path / "my-yt-dlp")
        config = dataclasses.replace(base_config, ytdlp_location=binary)
        assert resolve_ytdlp(config) == str(binary)

    def test_config_override_ignored_when_file_missing(self, base_config, tmp_path, monkeypatch):
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        config = dataclasses.replace(base_config, ytdlp_location=tmp_path / "does-not-exist")
        assert resolve_ytdlp(config) == "yt-dlp"

    def test_config_override_ignored_when_not_executable(self, base_config, tmp_path, monkeypatch):
        override = tmp_path / "override-yt-dlp"
        override.write_text("#!/bin/sh\n")
        override.chmod(0o644)
        fallback = _make_executable(tmp_path / "path-bin" / "yt-dlp")
        monkeypatch.setattr(shutil, "which", lambda name: str(fallback))
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        monkeypatch.setattr(ytdlp_resolver.sys, "platform", "linux")
        config = dataclasses.replace(base_config, ytdlp_location=override)

        assert resolve_ytdlp(config) == str(fallback)

    def test_verified_downloaded_copy_used(self, base_config, tmp_path, monkeypatch):
        bin_dir = tmp_path / "home" / "bin"
        downloaded = _make_executable(bin_dir / "yt-dlp")
        _write_receipt(downloaded)
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        monkeypatch.setattr(ytdlp_resolver, "ytdlp_download_dir", lambda: bin_dir)
        assert resolve_ytdlp(base_config) == str(downloaded)

    def test_downloaded_non_exec_falls_through(self, base_config, tmp_path, monkeypatch):
        bin_dir = tmp_path / "home" / "bin"
        bin_dir.mkdir(parents=True)
        downloaded = bin_dir / "yt-dlp"
        downloaded.write_text("#!/bin/sh\n")
        downloaded.chmod(0o644)
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        monkeypatch.setattr(ytdlp_resolver.sys, "platform", "linux")
        monkeypatch.setattr(ytdlp_resolver, "ytdlp_download_dir", lambda: bin_dir)
        assert resolve_ytdlp(base_config) == "yt-dlp"

    def test_frozen_bundle_bin_is_ignored(self, base_config, tmp_path, monkeypatch):
        """The app ships no yt-dlp, so _MEIPASS/bin must never resolve.

        A binary left there by an older install (or hand-planted) must not shadow
        the managed slot the updater writes — that slot is now the only copy the
        app knows how to keep fresh.
        """
        _make_executable(tmp_path / "bin" / "yt-dlp")
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", True, raising=False)
        monkeypatch.setattr(ytdlp_resolver.sys, "_MEIPASS", str(tmp_path), raising=False)
        monkeypatch.setattr(ytdlp_resolver.sys, "platform", "linux")
        monkeypatch.setattr(ytdlp_resolver, "ytdlp_download_dir", lambda: tmp_path / "home" / "bin")
        ytdlp_resolver._clear_cache()
        assert resolve_ytdlp(base_config) == "yt-dlp"

    def test_override_beats_downloaded(self, base_config, tmp_path, monkeypatch):
        override = _make_executable(tmp_path / "override-yt-dlp")
        download_dir = tmp_path / "home" / "bin"
        _make_executable(download_dir / "yt-dlp")
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        monkeypatch.setattr(ytdlp_resolver, "ytdlp_download_dir", lambda: download_dir)
        config = dataclasses.replace(base_config, ytdlp_location=override)
        assert resolve_ytdlp(config) == str(override)


class TestTierPrecedence:
    """Pin the relative order of the managed and PATH tiers.

    None of this was covered before: every test in this module nulls
    ``shutil.which``, so PATH never competed with another tier.
    """

    def test_verified_managed_beats_path(self, base_config, tmp_path, monkeypatch):
        """A completed update must actually take effect.

        With PATH first, "Update yt-dlp now" installed into ~/.anki_miner/bin but
        the app kept running the stale PATH binary — and the next check compared
        against that stale version, re-downloading every 24h forever.
        """
        download_dir = tmp_path / "home" / "bin"
        downloaded = _make_executable(download_dir / "yt-dlp")
        _write_receipt(downloaded)
        path_binary = _make_executable(tmp_path / "path-bin" / "yt-dlp")
        monkeypatch.setattr(shutil, "which", lambda name: str(path_binary))
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        monkeypatch.setattr(ytdlp_resolver, "ytdlp_download_dir", lambda: download_dir)
        assert resolve_ytdlp(base_config) == str(downloaded)

    def test_path_wins_when_no_managed_copy(self, base_config, tmp_path, monkeypatch):
        """Users who never used the updater keep their own binary."""
        download_dir = tmp_path / "home" / "bin"
        path_binary = _make_executable(tmp_path / "path-bin" / "yt-dlp")
        monkeypatch.setattr(shutil, "which", lambda name: str(path_binary))
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        monkeypatch.setattr(ytdlp_resolver, "ytdlp_download_dir", lambda: download_dir)
        assert resolve_ytdlp(base_config) == str(path_binary)


class TestInterpreterSiblingTier:
    """The pip/pipx console script next to ``sys.executable``.

    ``pipx install anki_miner`` puts a working yt-dlp in the pipx venv's ``bin/``,
    which is not on PATH, so without this tier it is never found.
    """

    def test_sibling_used_when_nothing_else_resolves(self, base_config, tmp_path, monkeypatch):
        venv_bin = tmp_path / "venv" / "bin"
        sibling = _make_executable(venv_bin / "yt-dlp")
        monkeypatch.setattr(ytdlp_resolver.sys, "executable", str(venv_bin / "python"))
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        monkeypatch.setattr(ytdlp_resolver.sys, "platform", "linux")
        monkeypatch.setattr(ytdlp_resolver, "ytdlp_download_dir", lambda: tmp_path / "home" / "bin")
        ytdlp_resolver._clear_cache()
        assert resolve_ytdlp(base_config) == str(sibling)

    def test_sibling_skipped_when_frozen(self, base_config, tmp_path, monkeypatch):
        """In a frozen bundle ``sys.executable`` is the app, not an interpreter."""
        app_dir = tmp_path / "app"
        _make_executable(app_dir / "yt-dlp")
        monkeypatch.setattr(ytdlp_resolver.sys, "executable", str(app_dir / "AnkiMiner"))
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", True, raising=False)
        monkeypatch.setattr(ytdlp_resolver.sys, "_MEIPASS", str(tmp_path / "meipass"), raising=False)
        monkeypatch.setattr(ytdlp_resolver.sys, "platform", "linux")
        monkeypatch.setattr(ytdlp_resolver, "ytdlp_download_dir", lambda: tmp_path / "home" / "bin")
        ytdlp_resolver._clear_cache()
        assert resolve_ytdlp(base_config) == "yt-dlp"

    def test_sibling_inside_managed_dir_is_refused(self, base_config, tmp_path, monkeypatch):
        """The sibling tier must not become a second laundering route.

        If ``sys.executable`` sits in (or symlinks into) the managed directory, a
        receiptless managed binary must still never be selected — the same property
        the PATH tier is guarded for.
        """
        download_dir = tmp_path / "home" / "bin"
        receiptless = _make_executable(download_dir / "yt-dlp")
        assert receiptless.exists()
        monkeypatch.setattr(ytdlp_resolver.sys, "executable", str(download_dir / "python"))
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        monkeypatch.setattr(ytdlp_resolver.sys, "platform", "linux")
        monkeypatch.setattr(ytdlp_resolver, "ytdlp_download_dir", lambda: download_dir)
        ytdlp_resolver._clear_cache()
        assert resolve_ytdlp(base_config) == "yt-dlp"

    def test_rejected_managed_path_hit_still_raises_with_sibling_present(self, base_config, tmp_path, monkeypatch):
        """The fail-closed raise must stay ahead of the sibling tier.

        Otherwise a rejected receiptless managed binary falls through to a real
        executable and the containment the raise exists for is silently defeated.
        """
        download_dir = tmp_path / "home" / "bin"
        receiptless = _make_executable(download_dir / "yt-dlp")
        venv_bin = tmp_path / "venv" / "bin"
        _make_executable(venv_bin / "yt-dlp")
        monkeypatch.setattr(shutil, "which", lambda name: str(receiptless))
        monkeypatch.setattr(ytdlp_resolver.sys, "executable", str(venv_bin / "python"))
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        monkeypatch.setattr(ytdlp_resolver.sys, "platform", "linux")
        monkeypatch.setattr(ytdlp_resolver, "ytdlp_download_dir", lambda: download_dir)
        ytdlp_resolver._clear_cache()
        with pytest.raises(FileNotFoundError, match="unverified managed yt-dlp"):
            resolve_ytdlp(base_config)


class TestYtdlpAvailable:
    """``ytdlp_available`` must absorb the fail-closed raise, unlike alass_available."""

    def test_true_for_a_verified_managed_copy(self, base_config, tmp_path, monkeypatch):
        download_dir = tmp_path / "home" / "bin"
        downloaded = _make_executable(download_dir / "yt-dlp")
        _write_receipt(downloaded)
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        monkeypatch.setattr(ytdlp_resolver, "ytdlp_download_dir", lambda: download_dir)
        assert ytdlp_resolver.ytdlp_available(base_config) is True

    def test_false_when_nothing_resolves(self, base_config, tmp_path, monkeypatch):
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        monkeypatch.setattr(ytdlp_resolver, "ytdlp_download_dir", lambda: tmp_path / "home" / "bin")
        assert ytdlp_resolver.ytdlp_available(base_config) is False

    def test_false_instead_of_raising_on_rejected_managed_path_hit(self, base_config, tmp_path, monkeypatch):
        """The rejection must not escape as FileNotFoundError.

        ValidationService.validate_setup documents itself as never raising and has
        no blanket try around its checks, so an availability probe that propagates
        would take the whole startup validation down.
        """
        download_dir = tmp_path / "home" / "bin"
        receiptless = _make_executable(download_dir / "yt-dlp")
        monkeypatch.setattr(shutil, "which", lambda name: str(receiptless))
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        monkeypatch.setattr(ytdlp_resolver, "ytdlp_download_dir", lambda: download_dir)
        ytdlp_resolver._clear_cache()
        with pytest.raises(FileNotFoundError):
            ytdlp_resolver.resolve_ytdlp(base_config)
        ytdlp_resolver._clear_cache()
        assert ytdlp_resolver.ytdlp_available(base_config) is False


class TestCaching:
    def test_cache_cleared_unmasks_fresh_download(self, base_config, tmp_path, monkeypatch):
        # First call: no download present -> bare literal.
        download_dir = tmp_path / "home" / "bin"
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        monkeypatch.setattr(ytdlp_resolver.sys, "platform", "linux")
        monkeypatch.setattr(ytdlp_resolver, "ytdlp_download_dir", lambda: download_dir)
        assert resolve_ytdlp(base_config) == "yt-dlp"

        # A download appears after startup; without _clear_cache the stale
        # literal would be returned. The updater calls _clear_cache() post-install.
        downloaded = _make_executable(download_dir / "yt-dlp")
        _write_receipt(downloaded)
        ytdlp_resolver._clear_cache()
        assert resolve_ytdlp(base_config) == str(downloaded)

    def test_cache_does_not_mask_changed_override(self, base_config, tmp_path):
        first = _make_executable(tmp_path / "yt-dlp-a")
        second = _make_executable(tmp_path / "yt-dlp-b")
        cfg_a = dataclasses.replace(base_config, ytdlp_location=first)
        cfg_b = dataclasses.replace(base_config, ytdlp_location=second)
        assert resolve_ytdlp(cfg_a) == str(first)
        assert resolve_ytdlp(cfg_b) == str(second)

    def test_deleted_cached_override_unmasks_path_fallback(self, base_config, tmp_path, monkeypatch):
        override = _make_executable(tmp_path / "override-yt-dlp")
        fallback = _make_executable(tmp_path / "path-bin" / "yt-dlp")
        monkeypatch.setattr(shutil, "which", lambda name: str(fallback))
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        config = dataclasses.replace(base_config, ytdlp_location=override)
        assert resolve_ytdlp(config) == str(override)

        override.unlink()

        assert resolve_ytdlp(config) == str(fallback)

    def test_non_executable_cached_override_unmasks_path_fallback(self, base_config, tmp_path, monkeypatch):
        override = _make_executable(tmp_path / "override-yt-dlp")
        fallback = _make_executable(tmp_path / "path-bin" / "yt-dlp")
        monkeypatch.setattr(shutil, "which", lambda name: str(fallback))
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        monkeypatch.setattr(ytdlp_resolver.sys, "platform", "linux")
        config = dataclasses.replace(base_config, ytdlp_location=override)
        assert resolve_ytdlp(config) == str(override)

        override.chmod(0o644)

        assert resolve_ytdlp(config) == str(fallback)

    def test_deleted_cached_relative_override_unmasks_path_fallback(self, base_config, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        override = _make_executable(Path("yt-dlp"))
        fallback = _make_executable(tmp_path / "path-bin" / "yt-dlp")
        monkeypatch.setattr(shutil, "which", lambda name: str(fallback))
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        config = dataclasses.replace(base_config, ytdlp_location=override)
        assert resolve_ytdlp(config) == str(override)

        override.unlink()

        assert resolve_ytdlp(config) == str(fallback)

    def test_non_executable_cached_relative_override_unmasks_path_fallback(self, base_config, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        override = _make_executable(Path("yt-dlp"))
        fallback = _make_executable(tmp_path / "path-bin" / "yt-dlp")
        monkeypatch.setattr(shutil, "which", lambda name: str(fallback))
        monkeypatch.setattr(ytdlp_resolver.sys, "frozen", False, raising=False)
        monkeypatch.setattr(ytdlp_resolver.sys, "platform", "linux")
        config = dataclasses.replace(base_config, ytdlp_location=override)
        assert resolve_ytdlp(config) == str(override)

        override.chmod(0o644)

        assert resolve_ytdlp(config) == str(fallback)


def _acquirable_from_another_thread() -> bool:
    """True when a foreign thread can take the generation lock right now.

    The lock is an RLock, so a non-blocking acquire on the holding thread always
    succeeds — the probe has to run somewhere else to mean anything.
    """
    seen: list[bool] = []

    def probe() -> None:
        with ytdlp_resolver.managed_ytdlp_lock(blocking=False) as acquired:
            seen.append(acquired)

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join(10)
    assert not thread.is_alive()
    return seen == [True]


def _promotable_from_another_thread() -> bool:
    """True when a foreign thread could promote a new managed binary right now."""
    seen: list[bool] = []

    def probe() -> None:
        with ytdlp_resolver.managed_slot_promotion_lock() as acquired:
            seen.append(acquired)

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join(10)
    assert not thread.is_alive()
    return seen == [True]


class TestManagedLockTimeout:
    """``timeout`` bounds a blocking acquire for callers that can neither park nor give up instantly."""

    def _acquired_from_another_thread(self, *, timeout: float) -> bool:
        seen: list[bool] = []

        def probe() -> None:
            with ytdlp_resolver.managed_ytdlp_lock(timeout=timeout) as acquired:
                seen.append(acquired)

        thread = threading.Thread(target=probe)
        thread.start()
        thread.join(10)
        assert not thread.is_alive()
        return seen == [True]

    def test_expires_to_false_while_a_holder_keeps_the_lock(self):
        with ytdlp_resolver.managed_ytdlp_lock():
            assert not self._acquired_from_another_thread(timeout=0.2)

    def test_acquires_once_a_transient_holder_releases(self):
        holding = threading.Event()

        def hold() -> None:
            with ytdlp_resolver.managed_ytdlp_lock():
                holding.set()
                time.sleep(0.2)

        holder = threading.Thread(target=hold)
        holder.start()
        try:
            assert holding.wait(10)
            assert self._acquired_from_another_thread(timeout=10.0)
        finally:
            holder.join(10)
        assert not holder.is_alive()

    def test_rejects_a_timeout_on_a_non_blocking_acquire(self):
        """Meaningless combination — raise rather than silently ignore one of the two."""
        with pytest.raises(ValueError), ytdlp_resolver.managed_ytdlp_lock(blocking=False, timeout=1.0):
            pass

    def test_a_foreign_executable_still_passes_through(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ytdlp_resolver.paths, "ANKI_MINER_HOME", tmp_path / "home")
        with (
            ytdlp_resolver.managed_ytdlp_lock(),
            ytdlp_resolver.managed_ytdlp_lock("/usr/bin/yt-dlp", timeout=0.2) as acquired,
        ):
            assert acquired is True


class TestGenerationLock:
    """``ytdlp_generation_lock`` covers argv construction always, exec only for the managed slot."""

    @pytest.fixture(autouse=True)
    def _isolated_home(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ytdlp_resolver.paths, "ANKI_MINER_HOME", tmp_path / "home")

    def test_lock_is_held_while_the_command_is_built(self):
        with ytdlp_generation_lock():
            assert not _acquirable_from_another_thread()
        assert _acquirable_from_another_thread()

    def test_non_managed_executable_releases_before_execution(self):
        with ytdlp_generation_lock() as release_unless_managed:
            assert not _acquirable_from_another_thread()
            release_unless_managed("/usr/bin/yt-dlp")
            assert _acquirable_from_another_thread()

    def test_managed_executable_blocks_promotion_but_frees_the_lock(self, tmp_path):
        """A long managed-slot transfer must not park every other yt-dlp caller
        (probes, availability checks, diagnostics) until it exits; only the
        updater's promotion has to wait for it."""
        managed = tmp_path / "home" / "bin" / ytdlp_binary_name()
        with ytdlp_generation_lock() as release_unless_managed:
            assert not _acquirable_from_another_thread()  # resolution + argv stay serialised
            release_unless_managed(managed)  # the process starts here
            assert _acquirable_from_another_thread()
            assert not _promotable_from_another_thread()
        assert _promotable_from_another_thread()

    def test_a_sibling_of_the_managed_slot_also_blocks_promotion(self, tmp_path):
        """Anything inside the managed directory shares its Windows image lock."""
        staged = tmp_path / "home" / "bin" / "yt-dlp.new"
        with ytdlp_generation_lock() as release_unless_managed:
            release_unless_managed(staged)
            assert not _promotable_from_another_thread()
        assert _promotable_from_another_thread()

    def test_repeated_release_does_not_over_release(self):
        with ytdlp_generation_lock() as release_unless_managed:
            release_unless_managed("/usr/bin/yt-dlp")
            release_unless_managed("/usr/bin/yt-dlp")
        assert _acquirable_from_another_thread()

    def test_release_inside_an_outer_hold_leaves_the_outer_hold_intact(self):
        """Re-entrant use only drops this frame's count, never the caller's."""
        with ytdlp_resolver.managed_ytdlp_lock():
            with ytdlp_generation_lock() as release_unless_managed:
                release_unless_managed("/usr/bin/yt-dlp")
                assert not _acquirable_from_another_thread()
            assert not _acquirable_from_another_thread()
        assert _acquirable_from_another_thread()

    def test_exception_inside_the_block_releases(self):
        with pytest.raises(RuntimeError), ytdlp_generation_lock():
            raise RuntimeError("boom")
        assert _acquirable_from_another_thread()


class TestResolutionLogging:
    """Provenance receipts: which tier won, and why a managed binary was refused."""

    def test_stable_resolution_logs_one_receipt_across_two_calls(self, base_config, tmp_path, monkeypatch, caplog):
        monkeypatch.setattr(ytdlp_resolver.paths, "ANKI_MINER_HOME", tmp_path / "home")
        binary = _make_executable(ytdlp_download_dir() / ytdlp_binary_name())
        _write_receipt(binary)

        with caplog.at_level(logging.INFO, logger="anki_miner.utils.ytdlp_resolver"):
            assert resolve_ytdlp(base_config) == str(binary)
            ytdlp_resolver._clear_cache()
            assert resolve_ytdlp(base_config) == str(binary)

        receipts = [r for r in caplog.records if r.getMessage().startswith("yt-dlp resolved:")]
        assert len(receipts) == 1
        assert f"tier=managed path={binary} verified=True" in receipts[0].getMessage()

    def test_changed_override_logs_a_second_receipt(self, base_config, tmp_path, caplog):
        first = _make_executable(tmp_path / "first" / "yt-dlp")
        second = _make_executable(tmp_path / "second" / "yt-dlp")

        with caplog.at_level(logging.INFO, logger="anki_miner.utils.ytdlp_resolver"):
            resolve_ytdlp(dataclasses.replace(base_config, ytdlp_location=first))
            resolve_ytdlp(dataclasses.replace(base_config, ytdlp_location=second))

        receipts = [r for r in caplog.records if r.getMessage().startswith("yt-dlp resolved:")]
        assert len(receipts) == 2
        assert f"tier=override path={second}" in receipts[1].getMessage()

    def test_receipt_mismatch_is_refused_with_both_digests(self, base_config, tmp_path, monkeypatch, caplog):
        monkeypatch.setattr(ytdlp_resolver.paths, "ANKI_MINER_HOME", tmp_path / "home")
        binary = _make_executable(ytdlp_download_dir() / ytdlp_binary_name())
        receipt = _write_receipt(binary)
        binary.write_text("#!/bin/sh\n# tampered\n")
        binary.chmod(0o755)
        recorded = receipt.read_text().strip()
        computed = hashlib.sha256(binary.read_bytes()).hexdigest()

        with caplog.at_level(logging.INFO, logger="anki_miner.utils.ytdlp_resolver"):
            resolve_ytdlp(base_config)

        refusals = [r for r in caplog.records if "yt-dlp resolution refused:" in r.getMessage()]
        assert len(refusals) == 1
        assert refusals[0].levelno == logging.WARNING
        assert refusals[0].getMessage() == (
            f"yt-dlp resolution refused: reason=receipt_mismatch binary={binary} "
            f"receipt={receipt} recorded={recorded} computed={computed}"
        )

    def test_missing_receipt_is_refused_under_its_own_reason(self, base_config, tmp_path, monkeypatch, caplog):
        monkeypatch.setattr(ytdlp_resolver.paths, "ANKI_MINER_HOME", tmp_path / "home")
        binary = _make_executable(ytdlp_download_dir() / ytdlp_binary_name())

        with caplog.at_level(logging.INFO, logger="anki_miner.utils.ytdlp_resolver"):
            resolve_ytdlp(base_config)

        text = "\n".join(r.getMessage() for r in caplog.records)
        assert f"yt-dlp resolution refused: reason=receipt_missing binary={binary}" in text

    def test_malformed_receipt_is_refused_with_the_recorded_value(self, base_config, tmp_path, monkeypatch, caplog):
        monkeypatch.setattr(ytdlp_resolver.paths, "ANKI_MINER_HOME", tmp_path / "home")
        binary = _make_executable(ytdlp_download_dir() / ytdlp_binary_name())
        receipt = ytdlp_resolver.ytdlp_verification_receipt_path(binary)
        receipt.write_text("not-a-digest")

        with caplog.at_level(logging.INFO, logger="anki_miner.utils.ytdlp_resolver"):
            resolve_ytdlp(base_config)

        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "reason=receipt_malformed" in text
        assert "recorded=not-a-digest" in text

    def test_unreadable_receipt_reports_the_exception(self, base_config, tmp_path, monkeypatch, caplog):
        monkeypatch.setattr(ytdlp_resolver.paths, "ANKI_MINER_HOME", tmp_path / "home")
        binary = _make_executable(ytdlp_download_dir() / ytdlp_binary_name())
        receipt = ytdlp_resolver.ytdlp_verification_receipt_path(binary)
        receipt.write_text("x" * 64)

        def _boom(*args, **kwargs):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(Path, "read_text", _boom)

        with caplog.at_level(logging.INFO, logger="anki_miner.utils.ytdlp_resolver"):
            resolve_ytdlp(base_config)

        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "reason=receipt_unreadable" in text
        assert "error_type=PermissionError" in text
        assert "Permission denied" in text

    def test_unverified_managed_on_path_is_refused_before_the_raise(self, base_config, tmp_path, monkeypatch, caplog):
        monkeypatch.setattr(ytdlp_resolver.paths, "ANKI_MINER_HOME", tmp_path / "home")
        binary = _make_executable(ytdlp_download_dir() / ytdlp_binary_name())
        monkeypatch.setattr(shutil, "which", lambda name: str(binary))

        with (
            caplog.at_level(logging.INFO, logger="anki_miner.utils.ytdlp_resolver"),
            pytest.raises(FileNotFoundError),
        ):
            resolve_ytdlp(base_config)

        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "reason=unverified_managed_on_path" in text


def test_faked_interpreter_never_reaches_multiprocessing_spawn(no_sibling_ytdlp):
    """``multiprocessing.spawn`` copies ``sys.executable`` on its first import.

    A first import while ``no_sibling_ytdlp`` fakes the interpreter left every later
    process pool and resource tracker in that test worker exec'ing the fake path, so a
    dictionary import elsewhere in the run failed with ``BrokenPipeError``.
    """
    import multiprocessing.spawn

    assert str(no_sibling_ytdlp) not in os.fsdecode(multiprocessing.spawn.get_executable())
