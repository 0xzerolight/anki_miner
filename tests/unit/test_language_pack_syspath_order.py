"""Boot injection checks the disk before it asks whether a pack is supported.

``pack_supported`` costs ``find_spec`` probes, and boot used to ask it for every
code before looking at the pack folder, which is empty for most codes on most
machines (perf: about 0.1 s of every GUI start and command-line call). The
order changed; what lands on ``sys.path`` must not. Each scenario here compares
the additions with the old order's, spelled out below as the reference.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from anki_miner.languages.pack_spec import PackComponent
from anki_miner.services import language_pack_installer as installer


@pytest.fixture
def home(monkeypatch, tmp_path) -> Path:
    monkeypatch.setattr(installer.paths, "ANKI_MINER_HOME", tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def clean_syspath() -> Iterator[None]:
    saved = list(sys.path)
    yield
    sys.path[:] = saved


def _write_component(root: Path, comp: PackComponent, *, skip_sentinel: bool = False) -> None:
    directory = root / comp.import_name
    directory.mkdir(parents=True, exist_ok=True)
    sentinels = comp.sentinels[1:] if skip_sentinel else comp.sentinels
    for name in sentinels:
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_bytes(b"x")


def _components(code: str) -> tuple[PackComponent, ...]:
    pack = installer.load_pack(code)
    assert pack is not None
    return pack.components


def _old_order_additions() -> list[str]:
    """The roots the pre-change loop appended: ``pack_supported`` first, then the disk."""
    added: list[str] = []
    for code in installer.pack_codes():
        pack = installer.load_pack(code)
        if pack is None or not installer.pack_supported(code):
            continue
        root = installer.language_pack_root(code)
        if any(installer.component_complete(root, comp) for comp in pack.components):
            added.append(str(root))
    legacy_root = installer.legacy_ko_model_root()
    legacy_comp = next(c for c in _components("ko") if c.import_name == "kiwipiepy_model")
    if installer.component_complete(legacy_root, legacy_comp):
        added.append(str(legacy_root))
    return added


def _new_additions() -> list[str]:
    before = list(sys.path)
    installer.ensure_language_packs_on_syspath()
    return sys.path[len(before) :]


def _spy_pack_supported(monkeypatch) -> list[str]:
    asked: list[str] = []
    real = installer.pack_supported

    def _spy(code: str) -> bool:
        asked.append(code)
        return real(code)

    monkeypatch.setattr(installer, "pack_supported", _spy)
    return asked


def test_no_pack_on_disk_adds_nothing_and_asks_nothing(home, monkeypatch) -> None:
    expected = _old_order_additions()
    asked = _spy_pack_supported(monkeypatch)

    assert expected == []
    assert _new_additions() == expected
    assert asked == []


def test_an_empty_pack_folder_is_never_asked_about(home, monkeypatch) -> None:
    installer.language_pack_root("zh").mkdir(parents=True)
    asked = _spy_pack_supported(monkeypatch)

    assert _new_additions() == []
    assert asked == []


def test_a_complete_pack_is_appended_as_before(home, monkeypatch) -> None:
    _write_component(installer.language_pack_root("zh"), _components("zh")[0])
    expected = _old_order_additions()
    asked = _spy_pack_supported(monkeypatch)

    assert expected == [str(installer.language_pack_root("zh"))]
    assert _new_additions() == expected
    assert asked == ["zh"]


def test_an_incomplete_pack_is_skipped_as_before(home, monkeypatch) -> None:
    comp = _components("zh")[0]
    assert comp.sentinels, "the scenario needs a sentinel to leave out"
    _write_component(installer.language_pack_root("zh"), comp, skip_sentinel=True)
    expected = _old_order_additions()
    asked = _spy_pack_supported(monkeypatch)

    assert expected == []
    assert _new_additions() == expected
    assert asked == []


def test_a_complete_but_unsupported_pack_is_skipped_as_before(home, monkeypatch) -> None:
    real = installer.pack_supported
    monkeypatch.setattr(installer, "pack_supported", lambda code: code != "zh" and real(code))
    _write_component(installer.language_pack_root("zh"), _components("zh")[0])
    ko_model = next(c for c in _components("ko") if c.import_name == "kiwipiepy_model")
    _write_component(installer.language_pack_root("ko"), ko_model)
    expected = _old_order_additions()
    asked = _spy_pack_supported(monkeypatch)

    assert expected == [str(installer.language_pack_root("ko"))]
    assert _new_additions() == expected
    assert sorted(asked) == ["ko", "zh"]


def test_every_pack_complete_gives_the_same_additions_in_the_same_order(home) -> None:
    for code in installer.pack_codes():
        pack = installer.load_pack(code)
        if pack is not None:
            for comp in pack.components:
                _write_component(installer.language_pack_root(code), comp)
    expected = _old_order_additions()

    assert len(expected) >= 2, "the scenario must append several roots to pin their order"
    assert _new_additions() == expected


def test_the_legacy_korean_root_is_unchanged(home) -> None:
    legacy_comp = next(c for c in _components("ko") if c.import_name == "kiwipiepy_model")
    _write_component(installer.legacy_ko_model_root(), legacy_comp)
    expected = _old_order_additions()

    assert expected == [str(installer.legacy_ko_model_root())]
    assert _new_additions() == expected
