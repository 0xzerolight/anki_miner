"""The CUDA device count Settings -> Subtitles reads, counted in a child process.

``ctranslate2.get_cuda_device_count`` keeps the GIL through CUDA driver init, so
the in-process count froze the window while it was being built (perf). The
panel now asks ``_engine.cuda_device_count_isolated``, which spawns
``anki_miner.services.asr._cuda_probe`` (or, frozen, the bundle itself with
``ANKI_MINER_ASR_CUDA_PROBE`` set, routed by ``gui.app.main``), the twin of the
Vulkan probe. These tests pin the child's contract, the parent's parsing and
failure handling, the frozen route, and that nothing is memoized.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest

from anki_miner.services.asr import _engine
from anki_miner.services.asr._engine import cuda_device_count_isolated as _real_cuda_device_count_isolated

REPO_ROOT = Path(__file__).resolve().parents[2]
PROBE_MODULE = "anki_miner.services.asr._cuda_probe"


@pytest.fixture
def isolated_count(monkeypatch):
    """The real function (conftest stubs it to 0 so no test spawns a child by accident)."""
    monkeypatch.setattr(_engine, "cuda_device_count_isolated", _real_cuda_device_count_isolated)
    monkeypatch.delattr(sys, "frozen", raising=False)
    _engine._reset_ct2_cuda_state()
    yield _engine.cuda_device_count_isolated
    _engine._reset_ct2_cuda_state()


def _completed(stdout: str, returncode: int = 0):
    def _run(argv, *args, **kwargs):
        return subprocess.CompletedProcess(args=argv, returncode=returncode, stdout=stdout, stderr="")

    return _run


# --- the child ---------------------------------------------------------------


def test_the_child_prints_the_count_after_putting_the_pack_on_sys_path(monkeypatch, capsys):
    from anki_miner.services.asr import _cuda_probe, asr_pack_installer

    order: list[str] = []

    def _count() -> int:
        order.append("count")
        return 2

    monkeypatch.setattr(asr_pack_installer, "ensure_asr_pack_on_syspath", lambda: order.append("syspath"))
    monkeypatch.setitem(sys.modules, "ctranslate2", types.SimpleNamespace(get_cuda_device_count=_count))

    assert _cuda_probe.main() == 0
    assert capsys.readouterr().out == "2\n"
    assert order == ["syspath", "count"]


@pytest.mark.parametrize("failure", [ImportError("no ctranslate2"), OSError("libcudart missing")])
def test_any_failure_in_the_child_prints_zero_and_exits_zero(monkeypatch, capsys, failure):
    from anki_miner.services.asr import _cuda_probe, asr_pack_installer

    def _boom() -> int:
        raise failure

    monkeypatch.setattr(asr_pack_installer, "ensure_asr_pack_on_syspath", lambda: None)
    monkeypatch.setitem(sys.modules, "ctranslate2", types.SimpleNamespace(get_cuda_device_count=_boom))

    assert _cuda_probe.main() == 0
    assert capsys.readouterr().out == "0\n"


def test_the_child_runs_as_a_module_and_prints_one_integer(tmp_path):
    """Real process, isolated home: one integer on stdout, exit 0 (the GPU count
    on this machine, 0 on a CI runner)."""
    proc = subprocess.run(
        [sys.executable, "-m", PROBE_MODULE],
        cwd=REPO_ROOT,
        env={**os.environ, "ANKI_MINER_HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    assert re.fullmatch(r"[0-9]+", proc.stdout.strip()), proc.stdout


# --- the parent ----------------------------------------------------------------


def test_the_parent_parses_the_childs_count(monkeypatch, isolated_count):
    monkeypatch.setattr(subprocess, "run", _completed("3\n"))

    assert isolated_count() == 3


def test_the_parent_runs_the_probe_module_detached_and_bounded(monkeypatch, isolated_count):
    seen: dict[str, object] = {}

    def _run(argv, *args, **kwargs):
        seen["argv"] = argv
        seen.update(kwargs)
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="1\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _run)
    monkeypatch.setattr(_engine, "no_window_kwargs", lambda: {"creationflags": 0x08000000})

    isolated_count()

    assert seen["argv"] == [sys.executable, "-m", PROBE_MODULE]
    assert seen["env"] is None
    assert seen["stdin"] is subprocess.DEVNULL
    assert seen["timeout"] == 15
    assert seen["creationflags"] == 0x08000000


def test_a_frozen_bundle_reruns_itself_with_the_probe_flag(monkeypatch, isolated_count):
    seen: dict[str, object] = {}

    def _run(argv, *args, **kwargs):
        seen["argv"] = argv
        seen["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="1\n", stderr="")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(subprocess, "run", _run)

    assert isolated_count() == 1
    assert seen["argv"] == [sys.executable]
    env = seen["env"]
    assert isinstance(env, dict)
    assert env.get("ANKI_MINER_ASR_CUDA_PROBE") == "1"


@pytest.mark.parametrize(
    "run",
    [
        _completed("3\n", returncode=1),
        _completed("not-a-number\n"),
        _completed(""),
    ],
    ids=["nonzero-exit", "garbage", "empty"],
)
def test_a_bad_answer_reads_as_zero(monkeypatch, isolated_count, run):
    monkeypatch.setattr(subprocess, "run", run)

    assert isolated_count() == 0


@pytest.mark.parametrize(
    "error",
    [subprocess.TimeoutExpired(cmd="probe", timeout=15), OSError("cannot spawn")],
    ids=["timeout", "spawn"],
)
def test_a_child_that_times_out_or_cannot_start_reads_as_zero(monkeypatch, isolated_count, error):
    def _raise(*args, **kwargs):
        raise error

    monkeypatch.setattr(subprocess, "run", _raise)

    assert isolated_count() == 0


def test_a_recorded_cuda_failure_answers_zero_without_a_child(monkeypatch, isolated_count):
    """Same rule as the in-process count: once CT2's CUDA failed in this
    process, nothing asks the driver again until a restart."""
    spawned: list[object] = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: spawned.append(a))
    _engine.mark_ct2_cuda_unusable("cublas missing")

    assert isolated_count() == 0
    assert spawned == []


def test_no_memo_every_call_spawns_its_own_child(monkeypatch, isolated_count):
    """After an in-session pack install the panel asks again, and only a new
    child can see the new ctranslate2."""
    answers = iter(["0\n", "1\n"])
    spawned: list[list[str]] = []

    def _run(argv, *args, **kwargs):
        spawned.append(argv)
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout=next(answers), stderr="")

    monkeypatch.setattr(subprocess, "run", _run)

    assert isolated_count() == 0
    assert isolated_count() == 1
    assert len(spawned) == 2


def test_memory_error_is_not_turned_into_zero(monkeypatch, isolated_count):
    def _oom(*args, **kwargs):
        raise MemoryError

    monkeypatch.setattr(subprocess, "run", _oom)

    with pytest.raises(MemoryError):
        isolated_count()


# --- the frozen route in gui.app.main --------------------------------------------


@pytest.fixture
def _restore_process_log_hooks():
    from anki_miner.gui import qt_log_bridge
    from anki_miner.utils import log_hooks

    try:
        yield
    finally:
        log_hooks.uninstall_process_log_hooks()
        qt_log_bridge.uninstall_qt_message_handler()


def test_the_flag_routes_main_into_the_probe_before_any_qt(monkeypatch, _restore_process_log_hooks):
    from anki_miner.gui import app
    from anki_miner.services.asr import _cuda_probe

    monkeypatch.setenv("ANKI_MINER_ASR_CUDA_PROBE", "1")
    monkeypatch.delenv("ANKI_MINER_SMOKE", raising=False)
    monkeypatch.delenv("ANKI_MINER_ASR_VULKAN_PROBE", raising=False)
    monkeypatch.setattr(_cuda_probe, "main", lambda: 7)

    def _no_qt(*args, **kwargs):
        raise AssertionError("QApplication must not be constructed in the probe branch")

    monkeypatch.setattr(app, "QApplication", _no_qt)

    with pytest.raises(SystemExit) as exc_info:
        app.main()

    assert exc_info.value.code == 7


def test_without_the_flag_main_does_not_enter_the_probe(monkeypatch, _restore_process_log_hooks):
    from anki_miner.gui import app
    from anki_miner.services.asr import _cuda_probe

    monkeypatch.delenv("ANKI_MINER_ASR_CUDA_PROBE", raising=False)
    monkeypatch.delenv("ANKI_MINER_ASR_VULKAN_PROBE", raising=False)
    monkeypatch.delenv("ANKI_MINER_SMOKE", raising=False)
    entered: list[None] = []
    monkeypatch.setattr(_cuda_probe, "main", lambda: entered.append(None) or 0)
    sentinel = RuntimeError("stop after the early-exit guards")

    def _stop(*args, **kwargs):
        raise sentinel

    monkeypatch.setattr(app, "_configure_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(app, "_apply_ui_zoom", _stop)

    with pytest.raises(RuntimeError) as exc_info:
        app.main()

    assert exc_info.value is sentinel
    assert entered == []
