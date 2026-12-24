"""Tests for anki_miner.services.asr.model_manager.

faster-whisper is intentionally NOT installed. The _engine seam is
monkeypatched so no real network calls or downloads occur.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from anki_miner.exceptions import DownloadFailed, SetupError
from anki_miner.services.asr import model_manager
from anki_miner.services.asr.model_manager import (
    DEFAULT_MODEL,
    KNOWN_MODELS,
    decode_language,
    download,
    is_downloaded,
)

# ---------------------------------------------------------------------------
# KNOWN_MODELS / DEFAULT_MODEL constants
# ---------------------------------------------------------------------------


def test_known_models_contains_large_v3_and_small():
    assert "large-v3" in KNOWN_MODELS
    assert "small" in KNOWN_MODELS


def test_known_models_is_frozenset():
    assert isinstance(KNOWN_MODELS, frozenset)


def test_default_model_is_large_v3():
    assert DEFAULT_MODEL == "large-v3"


def test_default_model_in_known_models():
    assert DEFAULT_MODEL in KNOWN_MODELS


# ---------------------------------------------------------------------------
# decode_language — Whisper language tokens per model
# ---------------------------------------------------------------------------


def test_decode_language_large_v3_keeps_cantonese():
    assert decode_language("large-v3", "yue") == "yue"


@pytest.mark.parametrize("language", ["ja", "zh"])
@pytest.mark.parametrize("model_name", ["small", "large-v3"])
def test_decode_language_passes_shared_tokens_through(model_name, language):
    assert decode_language(model_name, language) == language


def test_decode_language_small_refuses_cantonese_pointing_to_large_v3():
    with pytest.raises(SetupError, match="large-v3"):
        decode_language("small", "yue")


# ---------------------------------------------------------------------------
# is_downloaded — path-based checks (no real files needed, just tmp dirs)
# ---------------------------------------------------------------------------


def test_is_downloaded_false_when_models_root_missing(tmp_path):
    """Returns False when models_root doesn't exist at all."""
    missing = tmp_path / "nonexistent"
    assert is_downloaded("small", missing) is False


def test_is_downloaded_false_when_model_dir_empty(tmp_path):
    """Returns False when models_root exists but contains no model subdir."""
    assert is_downloaded("small", tmp_path) is False


def test_is_downloaded_false_when_model_bin_missing(tmp_path):
    """Returns False when a subdirectory exists but model.bin is absent."""
    subdir = tmp_path / "models--Systran--faster-whisper-small" / "snapshots" / "abc123"
    subdir.mkdir(parents=True)
    (subdir / "config.json").write_text("{}")
    (subdir / "tokenizer.json").write_text("{}")
    # No model.bin — should still be False
    assert is_downloaded("small", tmp_path) is False


def _write_model(subdir, *, payload=b"\x00", with_config=True):
    """Write a (by default complete) model layout under *subdir*."""
    subdir.mkdir(parents=True, exist_ok=True)
    (subdir / "model.bin").write_bytes(payload)
    if with_config:
        (subdir / "config.json").write_text("{}")


def test_is_downloaded_true_when_model_bin_present(tmp_path):
    """Returns True when a complete model (model.bin + config.json) is present."""
    subdir = tmp_path / "models--Systran--faster-whisper-small" / "snapshots" / "abc123"
    _write_model(subdir)
    assert is_downloaded("small", tmp_path) is True


def test_is_downloaded_recovers_dangling_backup(tmp_path):
    model_dir = tmp_path / "models--Systran--faster-whisper-small"
    backup = model_dir.with_name(model_dir.name + ".bak-20260721000000000001")
    _write_model(backup / "snapshots" / "abc123")

    assert is_downloaded("small", tmp_path) is True
    assert model_dir.is_dir()
    assert not backup.exists()


def test_is_downloaded_ignores_complete_model_below_backup_component(tmp_path):
    canonical = tmp_path / "cache"
    canonical.mkdir()
    (canonical / "partial").write_bytes(b"incomplete")
    backup = tmp_path / "cache.bak-2026-07-21T00:00:00"
    _write_model(backup / "faster-whisper-small")

    assert is_downloaded("small", tmp_path) is False


def test_is_downloaded_true_model_bin_directly_in_subdir(tmp_path):
    """Returns True even with a flat layout (model.bin one level under models_root)."""
    subdir = tmp_path / "faster-whisper-large-v3"
    _write_model(subdir)
    assert is_downloaded("large-v3", tmp_path) is True


def test_is_downloaded_false_when_config_sibling_missing(tmp_path):
    """A model.bin without its config.json sibling is an incomplete download."""
    subdir = tmp_path / "models--Systran--faster-whisper-small" / "snapshots" / "abc123"
    _write_model(subdir, with_config=False)
    assert is_downloaded("small", tmp_path) is False


def test_is_downloaded_false_when_model_bin_empty(tmp_path):
    """A zero-byte model.bin (truncated transfer) is not a complete model."""
    subdir = tmp_path / "models--Systran--faster-whisper-small" / "snapshots" / "abc123"
    _write_model(subdir, payload=b"")
    assert is_downloaded("small", tmp_path) is False


def test_is_downloaded_name_anchored_no_substring_false_positive(tmp_path):
    """'large' must not match a 'large-v3' directory (anchored name match, M5)."""
    subdir = tmp_path / "models--Systran--faster-whisper-large-v3" / "snapshots" / "abc"
    _write_model(subdir)
    assert is_downloaded("large-v3", tmp_path) is True
    assert is_downloaded("large", tmp_path) is False


def test_is_downloaded_false_when_only_model_bin_in_root(tmp_path):
    """Returns False when model.bin is at models_root level (not in a subdir)."""
    (tmp_path / "model.bin").write_bytes(b"\x00")
    assert is_downloaded("small", tmp_path) is False


def test_is_downloaded_name_aware_cross_model(tmp_path):
    """With only small's model.bin present, large-v3 is False and small is True."""
    # HF-cache layout: models--Systran--faster-whisper-small/snapshots/abc/model.bin
    small_snapshot = tmp_path / "models--Systran--faster-whisper-small" / "snapshots" / "abc123"
    _write_model(small_snapshot)

    assert is_downloaded("small", tmp_path) is True
    assert is_downloaded("large-v3", tmp_path) is False


# ---------------------------------------------------------------------------
# download — delegates to _engine.get_download_fn()
# ---------------------------------------------------------------------------


def _real_sig_download_fn(recorder):
    """A fake mirroring faster-whisper 1.2.1's ``download_model`` signature.

    Passing a kwarg the real function does not accept (e.g. the long-broken
    ``download_root``) raises ``TypeError`` here exactly as it would against the
    installed library — so these mocked tests can no longer hide a kwarg drift.
    """

    def fake(size_or_id, output_dir=None, local_files_only=False, cache_dir=None, revision=None, use_auth_token=None):
        recorder.append({"name": size_or_id, "cache_dir": cache_dir})
        return cache_dir

    return fake


def test_download_passes_cache_dir_not_download_root(monkeypatch, tmp_path):
    """Regression (faster-whisper 1.2.1): download() must call download_model with
    ``cache_dir`` — its real param — not the nonexistent ``download_root``.

    The fake uses the real signature, so the pre-fix ``download_root=`` call
    raises TypeError, reproducing the dead "Download model" button.
    """
    calls = []
    monkeypatch.setattr(model_manager._engine, "get_download_fn", lambda: _real_sig_download_fn(calls))

    download("small", tmp_path)

    assert len(calls) == 1
    assert calls[0]["name"] == "small"
    staging = Path(calls[0]["cache_dir"])
    assert staging.parent == tmp_path
    assert staging.name.startswith(".staging-small-")


@pytest.mark.asr
def test_real_download_model_accepts_our_kwargs():
    """The installed faster-whisper ``download_model`` must accept the kwargs
    model_manager passes. Guards against an upstream signature change that the
    mocked tests above (by design) cannot observe.
    """
    import inspect

    from anki_miner.services.asr import _engine

    inspect.signature(_engine.get_download_fn()).bind("small", cache_dir="/tmp/x")


def test_download_calls_download_fn_into_staging_under_models_root(monkeypatch, tmp_path):
    """download() fetches into a staging dir inside models_root, not models_root itself."""
    calls = []

    def fake_download_fn(name, *, cache_dir):
        calls.append({"name": name, "cache_dir": cache_dir})

    monkeypatch.setattr(model_manager._engine, "get_download_fn", lambda: fake_download_fn)

    download("small", tmp_path)

    assert len(calls) == 1
    assert calls[0]["name"] == "small"
    staging = Path(calls[0]["cache_dir"])
    # Staging lives under models_root (atomic same-filesystem promotion) and is
    # cleaned up afterwards.
    assert staging.parent == tmp_path
    assert staging.name.startswith(".staging-small-")
    assert not staging.exists()


def test_download_promotes_staged_model_into_models_root(monkeypatch, tmp_path):
    """A successful download moves the staged model tree into models_root."""

    def fake_download_fn(name, *, cache_dir):
        snap = Path(cache_dir) / f"models--Systran--faster-whisper-{name}" / "snapshots" / "rev"
        snap.mkdir(parents=True)
        (snap / "model.bin").write_bytes(b"\x00\x01")
        (snap / "config.json").write_text("{}")

    monkeypatch.setattr(model_manager._engine, "get_download_fn", lambda: fake_download_fn)

    download("small", tmp_path)

    assert is_downloaded("small", tmp_path) is True
    assert not any(p.name.startswith(".staging-") for p in tmp_path.iterdir())


def test_dir_install_fault_leaves_old_target_intact(monkeypatch, tmp_path):
    dest = tmp_path / "models--Systran--faster-whisper-small"
    old_snapshot = dest / "snapshots" / "old"
    old_snapshot.mkdir(parents=True)
    (old_snapshot / "model.bin").write_bytes(b"old model")
    (old_snapshot / "config.json").write_bytes(b"old config")

    def fake_download_fn(name, *, cache_dir):
        snap = Path(cache_dir) / f"models--Systran--faster-whisper-{name}" / "snapshots" / "new"
        snap.mkdir(parents=True)
        (snap / "model.bin").write_bytes(b"new model")
        (snap / "config.json").write_bytes(b"new config")

    real_replace = model_manager.os.replace

    def fail_promotion(src, dst):
        if Path(src).parent.name.startswith(".staging-small-") and Path(dst) == dest:
            raise OSError("promotion fault")
        return real_replace(src, dst)

    monkeypatch.setattr(model_manager._engine, "get_download_fn", lambda: fake_download_fn)
    monkeypatch.setattr(model_manager.os, "replace", fail_promotion)

    with pytest.raises(OSError, match="promotion fault"):
        download("small", tmp_path)

    assert (old_snapshot / "model.bin").read_bytes() == b"old model"
    assert (old_snapshot / "config.json").read_bytes() == b"old config"


def test_download_leaves_models_root_clean_on_failure(monkeypatch, tmp_path):
    """A download that raises mid-transfer must not leave a partial model behind."""

    def fake_download_fn(name, *, cache_dir):
        # Simulate a partial transfer then a failure.
        snap = Path(cache_dir) / f"models--Systran--faster-whisper-{name}" / "snapshots" / "rev"
        snap.mkdir(parents=True)
        (snap / "model.bin").write_bytes(b"\x00")  # truncated, no config.json
        raise RuntimeError("network drop")

    monkeypatch.setattr(model_manager._engine, "get_download_fn", lambda: fake_download_fn)

    with pytest.raises(RuntimeError):
        download("small", tmp_path)

    assert is_downloaded("small", tmp_path) is False
    assert list(tmp_path.iterdir()) == []  # staging cleaned, nothing promoted


def test_download_cancel_mid_transfer_promotes_nothing(monkeypatch, tmp_path):
    """A cancel set during the transfer discards the staged copy."""
    cancel = threading.Event()

    def fake_download_fn(name, *, cache_dir):
        snap = Path(cache_dir) / f"models--Systran--faster-whisper-{name}" / "snapshots" / "rev"
        snap.mkdir(parents=True)
        (snap / "model.bin").write_bytes(b"\x00\x01")
        (snap / "config.json").write_text("{}")
        cancel.set()  # user cancels just as the transfer completes

    monkeypatch.setattr(model_manager._engine, "get_download_fn", lambda: fake_download_fn)

    download("small", tmp_path, cancel_event=cancel)

    assert is_downloaded("small", tmp_path) is False
    assert list(tmp_path.iterdir()) == []


def test_download_creates_models_root_if_missing(monkeypatch, tmp_path):
    """download() must create models_root before calling the download function."""
    new_root = tmp_path / "new_dir" / "deeper"
    calls = []

    def fake_download_fn(name, *, cache_dir):
        calls.append(cache_dir)

    monkeypatch.setattr(model_manager._engine, "get_download_fn", lambda: fake_download_fn)

    download("large-v3", new_root)

    assert new_root.exists()
    assert len(calls) == 1


def test_download_passes_model_name_unchanged(monkeypatch, tmp_path):
    """The model name passed to the download fn must match the argument exactly."""
    received = {}

    def fake_download_fn(name, *, cache_dir):
        received["name"] = name

    monkeypatch.setattr(model_manager._engine, "get_download_fn", lambda: fake_download_fn)
    download("large-v3", tmp_path)
    assert received["name"] == "large-v3"


def test_download_with_cancel_event_not_set(monkeypatch, tmp_path):
    """download() with a cancel_event that is NOT set proceeds normally."""
    cancel = threading.Event()
    called = []

    def fake_download_fn(name, *, cache_dir):
        called.append(True)

    monkeypatch.setattr(model_manager._engine, "get_download_fn", lambda: fake_download_fn)
    download("small", tmp_path, cancel_event=cancel)
    assert called


def test_download_skips_if_cancel_event_already_set(monkeypatch, tmp_path):
    """download() must not call the download fn when cancel_event is pre-set."""
    cancel = threading.Event()
    cancel.set()
    called = []

    def fake_download_fn(name, *, cache_dir):
        called.append(True)

    monkeypatch.setattr(model_manager._engine, "get_download_fn", lambda: fake_download_fn)
    download("small", tmp_path, cancel_event=cancel)
    assert not called


def test_download_reclaims_staging_left_by_a_killed_download(monkeypatch, tmp_path):
    """A hard kill mid-transfer skips the finally; the orphaned .staging-* dir
    (up to ~3 GB of partial blobs) must be reclaimed by the next download."""
    orphan = tmp_path / ".staging-large-v3-dead1234"
    (orphan / "blobs").mkdir(parents=True)
    (orphan / "blobs" / "partial").write_bytes(b"\x00" * 1024)

    def fake_download_fn(name, *, cache_dir):
        snap = Path(cache_dir) / f"models--Systran--faster-whisper-{name}" / "snapshots" / "rev"
        snap.mkdir(parents=True)
        (snap / "model.bin").write_bytes(b"\x00\x01")
        (snap / "config.json").write_text("{}")

    monkeypatch.setattr(model_manager._engine, "get_download_fn", lambda: fake_download_fn)

    download("large-v3", tmp_path)

    assert is_downloaded("large-v3", tmp_path) is True
    assert not orphan.exists()


# ---------------------------------------------------------------------------
# download — a dropped connection is continued
# ---------------------------------------------------------------------------


class _Dropped(Exception):
    """Stands in for the HTTP client's own error."""


def _repo(cache_dir, name="small") -> Path:
    return Path(cache_dir) / f"models--Systran--faster-whisper-{name}"


def _drop_mid_transfer(name, *, cache_dir):
    """What huggingface_hub leaves: the ref, one finished file and one partial blob."""
    repo = _repo(cache_dir, name)
    for sub in ("refs", "blobs", "snapshots/rev"):
        (repo / sub).mkdir(parents=True)
    (repo / "refs" / "main").write_text("rev")
    (repo / "snapshots" / "rev" / "config.json").write_text("{}")
    (repo / "blobs" / "abc.incomplete").write_bytes(b"12345")
    raise _Dropped("connection reset")


@pytest.fixture
def dropped(monkeypatch, tmp_path):
    """A models root whose first download of ``small`` lost its connection."""
    monkeypatch.setattr(model_manager._engine, "download_connection_errors", lambda: (_Dropped,))
    monkeypatch.setattr(model_manager._engine, "get_download_fn", lambda: _drop_mid_transfer)
    with pytest.raises(DownloadFailed, match="^The model could not be downloaded. Check your internet connection"):
        download("small", tmp_path)
    return tmp_path


def test_a_dropped_download_is_continued(monkeypatch, dropped):
    found = {}

    def finish(name, *, cache_dir):
        repo = _repo(cache_dir, name)
        # Without this, an offline retry gets the unfinished snapshot back as a finished model.
        found["refs"] = (repo / "refs").exists()
        found["partial"] = (repo / "blobs" / "abc.incomplete").read_bytes()
        (repo / "snapshots" / "rev" / "model.bin").write_bytes(b"1234567")
        (repo / "blobs" / "abc.incomplete").rename(repo / "blobs" / "abc")
        (repo / "blobs" / "old.incomplete").write_bytes(b"older version")

    assert is_downloaded("small", dropped) is False
    monkeypatch.setattr(model_manager._engine, "get_download_fn", lambda: finish)

    download("small", dropped)

    assert found == {"refs": False, "partial": b"12345"}
    assert is_downloaded("small", dropped) is True
    assert not list(dropped.rglob("*.incomplete"))
    assert [p.name for p in dropped.iterdir()] == ["models--Systran--faster-whisper-small"]


def test_a_kept_partial_is_never_a_downloaded_model(tmp_path):
    _write_model(_repo(tmp_path / ".partial-small") / "snapshots" / "rev")

    assert is_downloaded("small", tmp_path) is False


def test_download_reports_the_staged_size_against_the_known_size(monkeypatch, tmp_path):
    seen: list[tuple[int, int]] = []
    reported = threading.Event()

    def progress(done, total, _message):
        seen.append((done, total))
        if done:
            reported.set()

    def fake_download_fn(name, *, cache_dir):
        blob = _repo(cache_dir, name) / "blobs" / "abc.incomplete"
        blob.parent.mkdir(parents=True)
        blob.write_bytes(b"12345")
        assert reported.wait(5)

    monkeypatch.setattr(model_manager, "_PROGRESS_INTERVAL_S", 0.01)
    monkeypatch.setattr(model_manager._engine, "get_download_fn", lambda: fake_download_fn)

    download("small", tmp_path, progress=progress)

    assert seen[-1] == (5, 480_000_000)
