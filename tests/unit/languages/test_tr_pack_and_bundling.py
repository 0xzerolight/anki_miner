"""The Turkish engine pack (zeyrek and its closure from PyPI), the extra, the bundle exclusions and the smoke leg."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tomllib
from pathlib import Path

from anki_miner.gui import app as app_module
from anki_miner.services.language_pack_installer import load_pack
from tests.unit.languages.test_zh_bundling import _list_body

ROOT = Path(__file__).resolve().parents[3]
SEED_ANCHOR = 'fetch_language_pack_seeds.py "$RUNNER_TEMP/lang_pack_seeds"'
#: What the engine actually imports when it analyses a word.
ENGINE = ("zeyrek",)
#: Shipped in the pack but never imported: zeyrek 0.2.0 imports nltk (and so regex and defusedxml) only to tokenize
#: text, and cloudpickle/joblib only through ``nltk.util.parallelize`` (judge finding 3: the generator's
#: ``NOT_IMPORTED_AT_RUNTIME`` is global and vi's underthesea does import them).
SHIPPED_UNIMPORTED = ("cloudpickle", "defusedxml", "joblib", "nltk", "regex")
#: May be reached from the probe and shipped by every bundle, each a requirements.lock pin: importing any
#: ``anki_miner.languages`` module pulls the app's own PyQt6 and pysubs2.
BUNDLE_RESIDENT = frozenset({"numpy", "PyQt6", "pysubs2"})
#: A Windows-only click/tqdm dependency the generator renders universal; the Windows bundle ships it (the _spacy case).
WINDOWS_BUNDLED = "colorama"


def _pack():
    pack = load_pack("tr")
    assert pack is not None
    return pack


def test_the_pack_is_the_engine_closure_from_pypi():
    pack = _pack()
    assert pack.requires == () and pack.approx_download_mb == 4
    assert {comp.import_name for comp in pack.components} == {WINDOWS_BUNDLED, *ENGINE, *SHIPPED_UNIMPORTED}
    assert all(comp.required for comp in pack.components)
    by_name = {comp.import_name: comp for comp in pack.components}
    assert by_name["regex"].per_platform is not None  # the one native wheel: cp312, per platform
    zeyrek = by_name["zeyrek"].universal
    assert zeyrek is not None and zeyrek.url.endswith("/zeyrek-0.2.0-py3-none-any.whl")
    # zeyrek 0.2.0's __init__ reads importlib.metadata.version("zeyrek"); the versioned directory also makes an
    # installed 0.1.3 pack incomplete, so it re-downloads.
    assert zeyrek.root_members == ("zeyrek-0.2.0.dist-info/",)


def test_the_manifest_leaves_out_what_the_bundle_already_ships():
    """click and tqdm are `requirements.lock` pins every bundle carries, so the pack never re-downloads them."""
    assert not {comp.import_name for comp in _pack().components} & {"click", "tqdm"}


_CLOSURE_PROBE = """
import json, sys, sysconfig
from pathlib import Path

before = set(sys.modules)
from anki_miner.languages.tr.analyzer import TurkishAnalyzer

TurkishAnalyzer().analyse("kitapları")
roots = {Path(sysconfig.get_paths()[key]).resolve() for key in ("purelib", "platlib")}
found = set()
for name in set(sys.modules) - before:
    origin = getattr(sys.modules[name], "__file__", None)
    if origin and any(root in Path(origin).resolve().parents for root in roots):
        found.add(name.split(".")[0])
print(json.dumps(sorted(found)))
"""


def test_every_third_party_module_the_engine_imports_is_pack_or_bundle_content():
    result = subprocess.run(
        [sys.executable, "-c", _CLOSURE_PROBE], capture_output=True, text=True, check=True, cwd=ROOT
    )
    imported = set(json.loads(result.stdout.strip().splitlines()[-1])) - {"anki_miner"}
    assert set(ENGINE) <= imported <= {comp.import_name for comp in _pack().components} | BUNDLE_RESIDENT
    lock = (ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines()
    assert all(any(line.startswith(f"{name}==") for line in lock) for name in BUNDLE_RESIDENT)


def test_the_engine_import_names_resolve_here():
    """The engine components only: colorama is Windows-only and absent from a Linux/macOS dev venv (decision 8)."""
    pack = _pack()
    engine = tuple(comp for comp in pack.components if comp.import_name != WINDOWS_BUNDLED)
    assert all(importlib.util.find_spec(comp.import_name) is not None for comp in engine if comp.required)


def test_the_extra_and_the_aggregate():
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    assert extras["tr"] == ["zeyrek>=0.2.0,<0.2.1"]  # the analyzer reads 0.2.0 internals (judge finding 4)
    assert "anki-miner[tr]" in extras["languages"]


def test_the_release_workflow_seeds_and_smokes_turkish():
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    seed_lines = [line for line in workflow.splitlines() if SEED_ANCHOR in line]
    assert seed_lines
    for line in seed_lines:
        codes = line.split('"$RUNNER_TEMP/lang_pack_seeds"', 1)[1].split()
        assert "tr" in codes and codes.index("tr") < codes.index("asr")
    requested = [line.split(":", 1)[1].split() for line in workflow.splitlines() if "BUNDLE_SMOKE_LANGS:" in line]
    assert requested and all("tr" in group for group in requested)


def test_the_spec_excludes_the_engine_but_not_colorama():
    excludes = _list_body("excludes")
    for name in (*ENGINE, "defusedxml", "nltk", "regex"):
        assert f'"{name}",' in excludes, f"anki_miner.spec does not exclude {name}"
    assert f'"{WINDOWS_BUNDLED}",' not in excludes


def test_the_tr_leg_passes_in_process(capsys):
    assert app_module._run_language_bundled_smoke("tr") == 0
    assert "BUNDLED_SMOKE_PASS: language tr" in capsys.readouterr().out
