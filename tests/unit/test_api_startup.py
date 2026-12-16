"""Import costs of API lookups, in a fresh interpreter like an external caller's."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("command", ["version", "profiles", "settings-export"])
def test_api_lookup_leaves_mining_and_fetch_handlers_unloaded(command, tmp_path):
    # A wall-time bound would depend on the machine. Check which work was avoided instead.
    script = """
import sys
from anki_miner.cli import main
status = main(sys.argv[1:])
for name in (
    "anki_miner.cli.runner",
    "anki_miner.cli.api.fetch",
    "anki_miner.gui.app",
    "anki_miner.services.definition_service",
    "anki_miner.services.media_extractor",
    "anki_miner.services.validation_service",
):
    if name in sys.modules:
        raise RuntimeError(f"Unexpected import: {name}")
sys.exit(status)
"""
    args = ["--api", command]
    if command == "settings-export":
        args += ["--language", "ja", "--out", str(tmp_path / "settings.json")]
    result = subprocess.run(
        [sys.executable, "-c", script, *args],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "ANKI_MINER_HOME": str(tmp_path)},
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    verdict = json.loads(result.stdout)
    assert verdict["command"] == command and verdict["ok"] is True


def test_service_exports_resolve_to_their_original_classes():
    from anki_miner import services

    for name in services.__all__:
        cls = getattr(services, name)
        assert cls.__name__ == name
        assert cls is getattr(services, name)
    assert not hasattr(services, "UnknownService")


def test_deferred_services_are_discoverable():
    from anki_miner import services

    assert set(services.__all__) <= set(dir(services))
