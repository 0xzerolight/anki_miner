"""Tests for the mokuro installer: uv download/verify/place, venv, pip install, cancel."""

from __future__ import annotations

import hashlib
import io
import re
import tarfile
import threading
import zipfile
from pathlib import Path

import pytest

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions import OperationCancelled, SetupError
from anki_miner.services import mokuro_installer as mi
from anki_miner.services.ocr.recognizers import RECOGNIZERS
from anki_miner.utils.process_supervisor import SupervisedResult, SupervisedState
from tests.unit._ocr_profiles import with_recognizer


def _tar_with_uv(tmp_path: Path, member_dir: str) -> tuple[Path, str]:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b"#!/bin/sh\necho uv\n"
        info = tarfile.TarInfo(f"{member_dir}/uv")
        info.size = len(data)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(data))
    archive = tmp_path / "uv.tar.gz"
    archive.write_bytes(buf.getvalue())
    return archive, hashlib.sha256(buf.getvalue()).hexdigest()


def _zip_with_uv(tmp_path: Path) -> tuple[Path, str]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("uv.exe", b"MZ")
    archive = tmp_path / "uv.zip"
    archive.write_bytes(buf.getvalue())
    return archive, hashlib.sha256(buf.getvalue()).hexdigest()


@pytest.fixture
def linux(monkeypatch):
    monkeypatch.setattr(mi.sys, "platform", "linux")
    monkeypatch.setattr(mi.platform, "machine", lambda: "x86_64")


def _spec_for(archive: Path, sha: str, *, kind: str, member: str) -> mi._UvSpec:
    return mi._UvSpec(
        url=f"https://github.com/astral-sh/uv/releases/download/{mi.UV_VERSION}/{archive.name}",
        sha256=sha,
        archive_kind=kind,
        member=member,
    )


def _ok_run(calls: list[list[str]]):
    def fake(cmd, **kwargs):
        calls.append([str(c) for c in cmd])
        cb = kwargs.get("line_callback")
        if cb and "pip" in calls[-1]:
            cb("Resolved 46 packages in 2.31s")
            cb("Installed 46 packages in 1.20s")
        return SupervisedResult(SupervisedState.COMPLETED, 0, "", "")

    return fake


def test_supported_on_known_targets(monkeypatch):
    for plat, machine in (
        ("linux", "x86_64"),
        ("linux", "aarch64"),
        ("darwin", "arm64"),
        ("darwin", "x86_64"),
        ("win32", "AMD64"),
    ):
        monkeypatch.setattr(mi.sys, "platform", plat)
        monkeypatch.setattr(mi.platform, "machine", lambda m=machine: m)
        assert mi.mokuro_install_supported(), (plat, machine)
    monkeypatch.setattr(mi.sys, "platform", "linux")
    monkeypatch.setattr(mi.platform, "machine", lambda: "riscv64")
    assert not mi.mokuro_install_supported()


def test_python_request_is_an_exact_patch_version():
    """A minor-only request (``3.12``) makes uv reach the interpreter through its
    ``cpython-3.12-<platform>`` minor-version link, a junction on Windows that the
    OS can refuse with os error 448 (untrusted mount point) on every install after
    the first. An exact patch makes uv use the real install directory."""
    assert re.fullmatch(r"\d+\.\d+\.\d+", mi.MOKURO_PYTHON), mi.MOKURO_PYTHON


def test_every_pinned_spec_is_well_formed():
    for spec in mi._UV_SPECS.values():
        assert spec.url.startswith(f"https://github.com/astral-sh/uv/releases/download/{mi.UV_VERSION}/uv-")
        assert len(spec.sha256) == 64 and spec.archive_kind in ("tar.gz", "zip")


def test_full_install_places_uv_then_runs_venv_and_pip(linux, tmp_path, monkeypatch):
    archive, sha = _tar_with_uv(tmp_path, "uv-x86_64-unknown-linux-gnu")
    monkeypatch.setattr(
        mi, "_current_spec", lambda: _spec_for(archive, sha, kind="tar.gz", member="uv-x86_64-unknown-linux-gnu/uv")
    )
    monkeypatch.setattr(mi, "download_to_temp", lambda url, **kw: archive)
    calls: list[list[str]] = []
    monkeypatch.setattr(mi, "run_supervised", _ok_run(calls))
    bin_root, uv_root = tmp_path / "bin", tmp_path / "uv"
    shim = uv_root / "mokuro" / "bin" / "mokuro"

    def _write_shim(cmd, **kwargs):
        result = _ok_run(calls)(cmd, **kwargs)
        if "pip" in [str(c) for c in cmd]:
            shim.parent.mkdir(parents=True, exist_ok=True)
            shim.write_text("#!/x\n")
            shim.chmod(0o755)
        return result

    monkeypatch.setattr(mi, "run_supervised", _write_shim)
    statuses: list[str] = []
    out = mi.install_mokuro(bin_root, uv_root, status=statuses.append)

    assert out == shim
    uv = bin_root / "uv"
    assert uv.is_file() and uv.stat().st_mode & 0o111
    assert (bin_root / "uv.version").read_text().strip() == mi.UV_VERSION
    venv_cmd, pip_cmd = calls
    assert venv_cmd == [str(uv), "venv", "--python", mi.MOKURO_PYTHON, "--clear", str(uv_root / "mokuro")]
    assert pip_cmd == [
        str(uv),
        "pip",
        "install",
        "--python",
        str(uv_root / "mokuro" / "bin" / "python"),
        "--torch-backend",
        "auto",
        mi.MOKURO_REQUIREMENT,
    ]
    assert statuses == [
        mi.STATUS_DOWNLOADING_UV,
        mi.STATUS_PREPARING_PYTHON,
        mi.STATUS_INSTALLING_MOKURO,
        "Resolved 46 packages in 2.31s",
        mi.STATUS_DOWNLOADING_PACKAGES,
        "Installed 46 packages in 1.20s",
    ]


def test_uv_env_is_self_contained(linux, tmp_path, monkeypatch):
    for name in ("VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONHOME", "PYTHONPATH"):
        monkeypatch.setenv(name, "/host")
    env = mi._uv_env(tmp_path / "uv")
    assert env["UV_PYTHON_INSTALL_DIR"] == str(tmp_path / "uv" / "python")
    assert env["UV_PYTHON_PREFERENCE"] == "only-managed"
    assert env["UV_NO_CACHE"] == "1" and env["UV_NO_CONFIG"] == "1" and env["UV_NO_PROGRESS"] == "1"
    assert not {"VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONHOME", "PYTHONPATH"} & env.keys()


def test_windows_zip_member_and_exe_name(tmp_path, monkeypatch):
    monkeypatch.setattr(mi.sys, "platform", "win32")
    monkeypatch.setattr(mi.platform, "machine", lambda: "AMD64")
    archive, sha = _zip_with_uv(tmp_path)
    spec = _spec_for(archive, sha, kind="zip", member="uv.exe")
    (tmp_path / "bin").mkdir()
    target = mi._place_uv(archive, spec, tmp_path / "bin")
    assert target == tmp_path / "bin" / "uv.exe" and target.read_bytes() == b"MZ"


def test_sha_mismatch_refuses(linux, tmp_path, monkeypatch):
    archive, _sha = _tar_with_uv(tmp_path, "uv-x86_64-unknown-linux-gnu")
    monkeypatch.setattr(
        mi,
        "_current_spec",
        lambda: _spec_for(archive, "0" * 64, kind="tar.gz", member="uv-x86_64-unknown-linux-gnu/uv"),
    )
    monkeypatch.setattr(mi, "download_to_temp", lambda url, **kw: archive)
    with pytest.raises(SetupError):
        mi.install_mokuro(tmp_path / "bin", tmp_path / "uv")
    assert not (tmp_path / "bin" / "uv").exists()


def test_existing_uv_with_matching_receipt_is_not_redownloaded(linux, tmp_path, monkeypatch):
    bin_root = tmp_path / "bin"
    bin_root.mkdir()
    (bin_root / "uv").write_text("#!/x\n")
    (bin_root / "uv").chmod(0o755)
    (bin_root / "uv.version").write_text(mi.UV_VERSION)
    monkeypatch.setattr(mi, "download_to_temp", lambda *a, **k: pytest.fail("must not download"))
    calls: list[list[str]] = []
    shim = tmp_path / "uv" / "mokuro" / "bin" / "mokuro"

    def fake(cmd, **kwargs):
        calls.append([str(c) for c in cmd])
        shim.parent.mkdir(parents=True, exist_ok=True)
        shim.write_text("x")
        shim.chmod(0o755)
        return SupervisedResult(SupervisedState.COMPLETED, 0, "", "")

    monkeypatch.setattr(mi, "run_supervised", fake)
    mi.install_mokuro(bin_root, tmp_path / "uv")
    assert len(calls) == 2


def test_pip_failure_raises_with_tail(linux, tmp_path, monkeypatch):
    bin_root = tmp_path / "bin"
    bin_root.mkdir()
    (bin_root / "uv").write_text("#!/x\n")
    (bin_root / "uv").chmod(0o755)
    (bin_root / "uv.version").write_text(mi.UV_VERSION)

    def fake(cmd, **kwargs):
        if "pip" in [str(c) for c in cmd]:
            kwargs["line_callback"]("error: No solution found when resolving dependencies")
            return SupervisedResult(SupervisedState.FAILED, 1, "", "")
        return SupervisedResult(SupervisedState.COMPLETED, 0, "", "")

    monkeypatch.setattr(mi, "run_supervised", fake)
    with pytest.raises(SetupError, match="No solution found"):
        mi.install_mokuro(bin_root, tmp_path / "uv")


def test_cancel_before_start_raises_operation_cancelled(linux, tmp_path, monkeypatch):
    ev = threading.Event()
    ev.set()
    monkeypatch.setattr(mi, "download_to_temp", lambda *a, **k: pytest.fail("must not download"))
    with pytest.raises(OperationCancelled):
        mi.install_mokuro(tmp_path / "bin", tmp_path / "uv", cancel_event=ev)


def test_supervised_cancel_raises_operation_cancelled(linux, tmp_path, monkeypatch):
    bin_root = tmp_path / "bin"
    bin_root.mkdir()
    (bin_root / "uv").write_text("#!/x\n")
    (bin_root / "uv").chmod(0o755)
    (bin_root / "uv.version").write_text(mi.UV_VERSION)
    monkeypatch.setattr(mi, "run_supervised", lambda *a, **k: SupervisedResult(SupervisedState.CANCELLED, None, "", ""))
    with pytest.raises(OperationCancelled):
        mi.install_mokuro(bin_root, tmp_path / "uv")


@pytest.mark.parametrize(
    ("state", "error"),
    [(SupervisedState.CANCELLED, OperationCancelled), (SupervisedState.FAILED, SetupError)],
)
def test_an_install_stopped_after_the_script_landed_is_not_installed(linux, tmp_path, monkeypatch, state, error):
    """uv places wheels in parallel, so mokuro's script can precede torch."""
    uv_root = tmp_path / "uv"
    _ready_uv(tmp_path / "bin")

    def fake(cmd, **kwargs):
        if "pip" not in [str(c) for c in cmd]:
            return SupervisedResult(SupervisedState.COMPLETED, 0, "", "")
        _managed_mokuro(uv_root)
        return SupervisedResult(state, 1, "", "")

    monkeypatch.setattr(mi, "run_supervised", fake)
    with pytest.raises(error):
        mi.install_mokuro(tmp_path / "bin", uv_root)

    assert mi.is_installed(uv_root) is False


def test_is_installed(linux, tmp_path):
    assert mi.is_installed(tmp_path / "uv") is False
    shim = tmp_path / "uv" / "mokuro" / "bin" / "mokuro"
    shim.parent.mkdir(parents=True)
    shim.write_text("x")
    shim.chmod(0o755)
    assert mi.is_installed(tmp_path / "uv") is True


# --- onnxruntime for the PP-OCR driver (a recogniser language only) -------------------


def _ready_uv(bin_root: Path) -> Path:
    bin_root.mkdir(parents=True, exist_ok=True)
    (bin_root / "uv").write_text("#!/x\n")
    (bin_root / "uv").chmod(0o755)
    (bin_root / "uv.version").write_text(mi.UV_VERSION)
    return bin_root / "uv"


def _onnxruntime_init(uv_root: Path) -> Path:
    return uv_root / "mokuro" / "lib" / "python3.12" / "site-packages" / "onnxruntime" / "__init__.py"


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")


def test_add_onnxruntime_installs_into_the_existing_venv_only(linux, tmp_path, monkeypatch):
    bin_root, uv_root = tmp_path / "bin", tmp_path / "uv"
    uv = _ready_uv(bin_root)
    monkeypatch.setattr(mi, "download_to_temp", lambda *a, **k: pytest.fail("must not download"))
    calls: list[list[str]] = []

    def fake(cmd, **kwargs):
        calls.append([str(c) for c in cmd])
        _touch(_onnxruntime_init(uv_root))
        return SupervisedResult(SupervisedState.COMPLETED, 0, "", "")

    monkeypatch.setattr(mi, "run_supervised", fake)
    mi.add_onnxruntime(bin_root, uv_root)
    assert calls == [
        [str(uv), "pip", "install", "--python", str(uv_root / "mokuro" / "bin" / "python"), mi.ONNXRUNTIME_REQUIREMENT]
    ]


def test_add_onnxruntime_refuses_a_success_without_the_package(linux, tmp_path, monkeypatch):
    bin_root = tmp_path / "bin"
    _ready_uv(bin_root)
    monkeypatch.setattr(mi, "run_supervised", lambda *a, **k: SupervisedResult(SupervisedState.COMPLETED, 0, "", ""))
    with pytest.raises(SetupError, match="onnxruntime is missing"):
        mi.add_onnxruntime(bin_root, tmp_path / "uv")


def test_onnxruntime_installed_probes_the_venv_site_packages(monkeypatch, tmp_path):
    uv_root = tmp_path / "uv"
    monkeypatch.setattr(mi.sys, "platform", "linux")
    assert mi.onnxruntime_installed(uv_root) is False
    _onnxruntime_init(uv_root).parent.mkdir(parents=True)
    assert mi.onnxruntime_installed(uv_root) is False  # a bare folder is not an importable package
    _touch(_onnxruntime_init(uv_root))
    assert mi.onnxruntime_installed(uv_root) is True

    monkeypatch.setattr(mi.sys, "platform", "win32")
    assert mi.onnxruntime_installed(uv_root) is False
    _touch(uv_root / "mokuro" / "Lib" / "site-packages" / "onnxruntime" / "__init__.py")
    assert mi.onnxruntime_installed(uv_root) is True


# --- manga_ocr_state: the one readiness rule --------------------------------------------


def _config(tmp_path: Path, language: str) -> AnkiMinerConfig:
    return AnkiMinerConfig(
        media_temp_folder=tmp_path / "tmp",
        uv_root=tmp_path / "uv",
        video_ocr_models_root=tmp_path / "models",
        language=language,
    )


def _managed_mokuro(uv_root: Path) -> None:
    shim = uv_root / "mokuro" / "bin" / "mokuro"
    _touch(shim)
    shim.chmod(0o755)


def _korean_model(models_root: Path) -> None:
    model = RECOGNIZERS["korean"].model
    models_root.mkdir(parents=True, exist_ok=True)
    with (models_root / model.filename).open("wb") as f:
        f.truncate(model.size_bytes)  # sparse: the probe checks the exact size only


@pytest.mark.parametrize("found", [True, False])
def test_japanese_manga_ocr_needs_any_mokuro(linux, tmp_path, monkeypatch, found):
    seen = []
    monkeypatch.setattr(mi, "mokuro_available", lambda location, uv_root: seen.append((location, uv_root)) or found)
    config = _config(tmp_path, "ja")
    state = mi.manga_ocr_state(config)
    assert state == mi.MangaOcrState(available=found, mokuro=found)
    assert bool(state) is found
    assert seen == [(config.mokuro_location, config.uv_root)]


def test_a_recogniser_language_ignores_a_path_mokuro(linux, tmp_path, monkeypatch):
    """Review Focus 2: a pip/PATH mokuro cannot run the driver, so it counts for nothing."""
    with_recognizer(monkeypatch, mi, "ko", "korean")
    monkeypatch.setattr(mi, "mokuro_available", lambda *a: True)
    config = _config(tmp_path, "ko")
    _touch(_onnxruntime_init(config.uv_root))
    _korean_model(config.video_ocr_models_root)
    assert mi.manga_ocr_state(config) == mi.MangaOcrState(available=False, mokuro=False)


@pytest.mark.parametrize("present", [(), ("onnxruntime",), ("model",)])
def test_a_managed_mokuro_without_every_recogniser_part_is_not_ready(linux, tmp_path, monkeypatch, present):
    """Review Focus 1: the mokuro is there, so the tab offers the remaining parts, not a reinstall."""
    with_recognizer(monkeypatch, mi, "ko", "korean")
    config = _config(tmp_path, "ko")
    _managed_mokuro(config.uv_root)
    if "onnxruntime" in present:
        _touch(_onnxruntime_init(config.uv_root))
    if "model" in present:
        _korean_model(config.video_ocr_models_root)
    state = mi.manga_ocr_state(config)
    assert state == mi.MangaOcrState(available=False, mokuro=True)
    assert not state


def test_a_recogniser_language_with_every_part_is_ready(linux, tmp_path, monkeypatch):
    with_recognizer(monkeypatch, mi, "ko", "korean")
    config = _config(tmp_path, "ko")
    _managed_mokuro(config.uv_root)
    _touch(_onnxruntime_init(config.uv_root))
    _korean_model(config.video_ocr_models_root)
    state = mi.manga_ocr_state(config)
    assert state == mi.MangaOcrState(available=True, mokuro=True)
    assert state
