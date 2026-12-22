"""scripts/pin_language_pack.py: manifests are generated, never hand-written."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import zipfile
from pathlib import Path

import pytest

from anki_miner.languages.pack_spec import ArtifactSpec, LanguagePack, PackComponent

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "pin_language_pack.py"
_spec = importlib.util.spec_from_file_location("pin_language_pack", _SCRIPT)
assert _spec is not None and _spec.loader is not None
pin = importlib.util.module_from_spec(_spec)
sys.modules["pin_language_pack"] = pin
_spec.loader.exec_module(pin)

_MODEL_URL = "https://github.com/explosion/spacy-models/releases/download/x/xx_model-1.0-py3-none-any.whl"


def _exec_manifest(text: str) -> LanguagePack:
    namespace: dict[str, object] = {}
    exec(compile(text, "pack.py", "exec"), namespace)  # noqa: S102
    return namespace["PACK"]  # type: ignore[return-value]


def _release(digest: str | None = None, size: int = 1) -> dict[str, object]:
    return {
        "assets": [
            {
                "name": "xx_model-1.0-py3-none-any.whl",
                "browser_download_url": _MODEL_URL,
                "digest": digest,
                "size": size,
            }
        ]
    }


def _project_black_mode():
    """The mode ``black --check .`` runs with, read by black's own pyproject parser."""
    import black

    config = black.parse_pyproject_toml(str(_ROOT / "pyproject.toml"))
    return config, black.Mode(
        line_length=config["line_length"],
        target_versions={black.TargetVersion[version.upper()] for version in config["target_version"]},
    )


def test_a_model_pack_renders_to_the_expected_manifest():
    release = {
        "assets": [
            {
                "name": "de_core_news_sm-3.8.0-py3-none-any.whl",
                "browser_download_url": "https://github.com/explosion/spacy-models/releases/download/de_core_news_sm-3.8.0/de_core_news_sm-3.8.0-py3-none-any.whl",
                "digest": None,  # the real spaCy model assets report none
                "size": 14_000_000,
            }
        ]
    }
    resolved = pin.resolve_model(
        "de",
        "de_core_news_sm",
        "3.8.0",
        ("_spacy",),
        fetch_json=lambda url: release,
        hash_download=lambda url: ("a" * 64, 14_000_000),
    )

    pack = _exec_manifest(pin.render_manifest(resolved))

    assert pack == LanguagePack(
        code="de",
        approx_download_mb=14,
        requires=("_spacy",),
        components=(
            PackComponent(
                import_name="de_core_news_sm",
                required=True,
                sentinels=("__init__.py", "de_core_news_sm-3.8.0/config.cfg", "de_core_news_sm-3.8.0/meta.json"),
                universal=ArtifactSpec(
                    url=release["assets"][0]["browser_download_url"],
                    sha256="a" * 64,
                    kind="wheel",
                    member_prefix="de_core_news_sm/",
                ),
            ),
        ),
    )


def test_a_runtime_pack_resolves_per_platform_and_subtracts_the_lock(tmp_path):
    lock = tmp_path / "requirements.lock"
    lock.write_text("# pins\nnumpy==2.5.0\n", encoding="utf-8")
    compiled: list[list[str]] = []

    def run_compile(args, stdin):
        compiled.append(args)
        return "blis==1.3.0\nnumpy==2.5.0\nwasabi==1.1.3\n"

    def wheel(name, version, tag, sha):
        filename = f"{name}-{version}-{tag}.whl"
        return {
            "filename": filename,
            "url": f"https://files.pythonhosted.org/packages/xx/{filename}",
            "digests": {"sha256": sha * 64},
            "size": 1_048_576,
            "packagetype": "bdist_wheel",
        }

    index = {
        "blis": {
            "urls": [
                wheel("blis", "1.3.0", "cp312-cp312-manylinux_2_17_x86_64.manylinux2014_x86_64", "1"),
                wheel("blis", "1.3.0", "cp312-cp312-manylinux_2_17_aarch64.manylinux2014_aarch64", "2"),
                wheel("blis", "1.3.0", "cp312-cp312-win_amd64", "3"),
                wheel("blis", "1.3.0", "cp312-cp312-macosx_11_0_arm64", "4"),
                wheel("blis", "1.3.0", "cp312-cp312-macosx_10_13_x86_64", "5"),
            ]
        },
        "wasabi": {"urls": [wheel("wasabi", "1.1.3", "py3-none-any", "6")]},
    }

    resolved = pin.resolve_runtime(
        "_spacy",
        ["spacy>=3.8,<3.8.15"],
        "3.12",
        lock,
        run_compile=run_compile,
        fetch_json=lambda url: index[url.split("/pypi/")[1].split("/")[0]],
        read_top_level=lambda artifact: [artifact["filename"].split("-")[0]],
    )
    pack = _exec_manifest(pin.render_manifest(resolved))

    per_platform = [args for args in compiled if "--python-platform" in args]
    assert len(per_platform) == len(pin.PLATFORMS) and all("--constraint" in args for args in compiled)
    assert [comp.import_name for comp in pack.components] == ["blis", "wasabi"]
    blis, wasabi = pack.components
    assert blis.abi == (3, 12) and set(blis.per_platform) == set(pin.PLATFORMS)
    assert blis.per_platform[("win32", "AMD64")].sha256 == "3" * 64
    assert wasabi.universal is not None and wasabi.abi is None
    # The committed fixture is written with sorted keys; re-rendering it must not
    # reorder the per-platform table, or the regeneration test below would fail.
    assert pin.render_manifest(json.loads(json.dumps(resolved, sort_keys=True))) == pin.render_manifest(resolved)


def test_a_lock_pin_only_an_extra_brings_stays_in_the_runtime_pack(tmp_path):
    """typer is in the lock through [asr] only; the frozen bundle never carries it, so the pack must."""
    lock = tmp_path / "requirements.lock"
    lock.write_text("numpy==2.5.0\ntyper==0.26.7\n", encoding="utf-8")
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\ndependencies = ["numpy"]\n', encoding="utf-8")

    def run_compile(args, stdin):
        if "--universal" in args:
            assert stdin == "numpy"
            return "numpy==2.5.0\n"
        return "numpy==2.5.0\ntyper==0.26.7\n"

    typer_wheel = {
        "filename": "typer-0.26.7-py3-none-any.whl",
        "url": "https://files.pythonhosted.org/packages/xx/typer-0.26.7-py3-none-any.whl",
        "digests": {"sha256": "7" * 64},
        "size": 4096,
        "packagetype": "bdist_wheel",
    }
    resolved = pin.resolve_runtime(
        "_spacy",
        ["spacy>=3.8,<3.8.15"],
        "3.12",
        lock,
        run_compile=run_compile,
        fetch_json=lambda url: {"urls": [typer_wheel]},
        read_top_level=lambda artifact: ["typer"],
        pyproject=pyproject,
    )

    assert [comp["import_name"] for comp in resolved["components"]] == ["typer"]


def test_a_runtime_pack_keeps_a_dist_info_root_and_drops_zeyrek_rs(tmp_path):
    """tr: zeyrek reads its own importlib.metadata version, so its .dist-info ships beside the package.

    Its Rust half is optional and unused, so it stays out and the pack keeps one wheel for every platform.
    """
    lock = tmp_path / "requirements.lock"
    lock.write_text("# pins\n", encoding="utf-8")
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text("[project]\ndependencies = []\n", encoding="utf-8")

    def wheel(name):
        filename = f"{name}-1.0-py3-none-any.whl"
        url = f"https://files.pythonhosted.org/packages/xx/{filename}"
        return {
            "filename": filename,
            "url": url,
            "digests": {"sha256": "c" * 64},
            "size": 4096,
            "packagetype": "bdist_wheel",
        }

    def resolve(roots):
        return pin.resolve_runtime(
            "tr",
            ["zeyrek"],
            "3.12",
            lock,
            run_compile=lambda args, stdin: "nltk==1.0\nzeyrek==1.0\nzeyrek-rs==1.0\n",
            fetch_json=lambda url: {"urls": [wheel(url.split("/pypi/")[1].split("/")[0])]},
            read_top_level=lambda artifact: [artifact["filename"].split("-")[0]],
            pyproject=pyproject,
            dist_info_roots=roots,
        )

    pack = _exec_manifest(pin.render_manifest(resolve(["Zeyrek"])))

    by_name = {comp.import_name: comp for comp in pack.components}
    assert set(by_name) == {"nltk", "zeyrek"}
    assert by_name["zeyrek"].universal.root_members == ("zeyrek-1.0.dist-info/",)
    assert by_name["nltk"].universal.root_members == ()
    with pytest.raises(SystemExit, match="dist-info-root"):
        resolve(["regex"])


def test_a_reported_digest_must_agree_with_the_download():
    with pytest.raises(SystemExit, match="disagrees"):
        pin.resolve_model(
            "xx",
            "xx_model",
            "1.0",
            (),
            fetch_json=lambda url: _release(digest="sha256:" + "b" * 64),
            hash_download=lambda url: ("a" * 64, 1),
        )


def test_a_download_of_the_wrong_size_is_refused():
    with pytest.raises(SystemExit, match="bytes"):
        pin.resolve_model(
            "xx",
            "xx_model",
            "1.0",
            (),
            fetch_json=lambda url: _release(size=5),
            hash_download=lambda url: ("a" * 64, 4),
        )


def test_an_interrupted_download_is_never_cached_or_hashed(tmp_path, monkeypatch):
    def interrupted(url, filename):
        Path(filename).write_bytes(b"par")
        raise OSError("connection reset")

    monkeypatch.setattr(pin.urllib.request, "urlretrieve", interrupted)
    with pytest.raises(OSError, match="connection reset"):
        pin.sha256_of_download(_MODEL_URL, cache=tmp_path)
    assert not (tmp_path / "xx_model-1.0-py3-none-any.whl").exists()

    def complete(url, filename):
        Path(filename).write_bytes(b"whole")

    monkeypatch.setattr(pin.urllib.request, "urlretrieve", complete)
    assert pin.sha256_of_download(_MODEL_URL, cache=tmp_path) == (hashlib.sha256(b"whole").hexdigest(), 5)
    assert not list(tmp_path.glob("*.part"))


def test_read_top_level_caches_only_a_complete_wheel(tmp_path, monkeypatch):
    artifact = {
        "filename": "zz-1.0-py3-none-any.whl",
        "url": "https://files.pythonhosted.org/p/zz-1.0-py3-none-any.whl",
    }

    def interrupted(url, filename):
        Path(filename).write_bytes(b"PK")
        raise OSError("timed out")

    monkeypatch.setattr(pin.urllib.request, "urlretrieve", interrupted)
    with pytest.raises(OSError, match="timed out"):
        pin.read_top_level(artifact, cache=tmp_path)
    assert not (tmp_path / artifact["filename"]).exists()

    def complete(url, filename):
        with zipfile.ZipFile(filename, "w") as zf:
            zf.writestr("zz/__init__.py", "")
            zf.writestr("zz-1.0.dist-info/RECORD", "zz/__init__.py,,\nzz-1.0.dist-info/RECORD,,\n")

    monkeypatch.setattr(pin.urllib.request, "urlretrieve", complete)
    assert pin.read_top_level(artifact, cache=tmp_path) == ["zz"]


def _cached_wheel(cache: Path, filename: str, members: list[str]) -> dict[str, object]:
    """A wheel already in the pin cache (so nothing is downloaded), its RECORD listing *members*."""
    dist_info = filename.split("-")[0] + "-1.0.dist-info"
    with zipfile.ZipFile(cache / filename, "w") as zf:
        for member in members:
            zf.writestr(member, "")
        zf.writestr(f"{dist_info}/RECORD", "".join(f"{m},,\n" for m in [*members, f"{dist_info}/RECORD"]))
    return {"filename": filename, "url": f"https://files.pythonhosted.org/p/{filename}"}


def test_a_stub_only_directory_beside_the_package_is_not_an_import_package(tmp_path):
    """wrapt 2.x ships PEP 561 ``wrapt-stubs/`` next to ``wrapt/``: not importable, so not a package."""
    artifact = _cached_wheel(
        tmp_path,
        "wrapt-1.0-py3-none-any.whl",
        ["wrapt/__init__.py", "wrapt-stubs/__init__.pyi", "wrapt-1.0.data/purelib/x.txt"],
    )
    assert pin.read_top_level(artifact, cache=tmp_path) == ["wrapt"]


def test_two_importable_top_level_directories_are_still_refused(tmp_path):
    lock = tmp_path / "requirements.lock"
    lock.write_text("", encoding="utf-8")
    artifact = _cached_wheel(tmp_path, "twin-1.0-py3-none-any.whl", ["alpha/__init__.py", "beta/__init__.py"])
    index = {"urls": [{**artifact, "digests": {"sha256": "0" * 64}, "size": 1, "packagetype": "bdist_wheel"}]}

    with pytest.raises(
        SystemExit, match=r"twin==1.0: expected one top-level package directory, found \['alpha', 'beta'\]"
    ):
        pin.resolve_runtime(
            "_x",
            ["twin"],
            "3.12",
            lock,
            run_compile=lambda args, stdin: "twin==1.0\n",
            fetch_json=lambda url: index,
            read_top_level=lambda artifact: pin.read_top_level(artifact, cache=tmp_path),
        )


def test_the_black_mode_is_the_projects_own():
    config, mode = _project_black_mode()

    assert pin._black_mode() == mode
    # A formatting key the generator does not read would let a committed
    # manifest drift from `black --check .`; only file-selection keys may exist.
    assert set(config) <= {"line_length", "target_version", "include", "exclude", "extend_exclude", "force_exclude"}


def test_the_rendered_manifest_is_black_stable():
    import black

    resolved = pin.resolve_model(
        "xx",
        "xx_model",
        "1.0",
        ("_spacy",),
        fetch_json=lambda url: _release(size=5),
        hash_download=lambda url: ("c" * 64, 5),
    )
    text = pin.render_manifest(resolved)

    _config, mode = _project_black_mode()
    assert black.format_str(text, mode=mode) == text
    assert "'" not in text.split('"""', 2)[2]  # every string literal is double-quoted


def test_a_distribution_without_a_package_directory_is_refused(tmp_path):
    lock = tmp_path / "requirements.lock"
    lock.write_text("", encoding="utf-8")
    index = {
        "urls": [
            {
                "filename": "six-1.0-py3-none-any.whl",
                "url": "https://files.pythonhosted.org/p/six-1.0-py3-none-any.whl",
                "digests": {"sha256": "0" * 64},
                "size": 1,
                "packagetype": "bdist_wheel",
            }
        ]
    }

    with pytest.raises(SystemExit, match="six"):
        pin.resolve_runtime(
            "_x",
            ["six"],
            "3.12",
            lock,
            run_compile=lambda args, stdin: "six==1.0\n",
            fetch_json=lambda url: index,
            read_top_level=lambda artifact: [],
        )


def test_a_model_pack_carries_companion_wheels_and_a_dist_info_root():
    """ru: the model plus pymorphy3's pure wheels; the dictionaries keep their .dist-info (entry points)."""
    index = {
        "pymorphy3": ("pymorphy3-2.0.6-py3-none-any.whl", 53_900, "pymorphy3"),
        "pymorphy3-dicts-ru": (
            "pymorphy3_dicts_ru-2.4.417150.4580142-py2.py3-none-any.whl",
            8_442_043,
            "pymorphy3_dicts_ru",
        ),
    }

    def fetch_json(url):
        name = url.split("/pypi/")[1].split("/")[0]
        filename, size, _package = index[name]
        return {
            "urls": [
                {
                    "filename": filename,
                    "packagetype": "bdist_wheel",
                    "url": f"https://files.pythonhosted.org/packages/xx/{filename}",
                    "digests": {"sha256": "b" * 64},
                    "size": size,
                }
            ]
        }

    def read_top_level(entry):
        return [next(package for filename, _size, package in index.values() if filename == entry["filename"])]

    model = pin.resolve_model(
        "xx",
        "xx_model",
        "1.0",
        ("_spacy",),
        fetch_json=lambda url: _release(size=15_259_622),
        hash_download=lambda url: ("a" * 64, 15_259_622),
    )
    resolved = pin.with_companion_wheels(
        model,
        ["pymorphy3==2.0.6", "pymorphy3-dicts-ru==2.4.417150.4580142"],
        ["pymorphy3_dicts_ru"],
        fetch_json,
        read_top_level,
    )

    pack = _exec_manifest(pin.render_manifest(resolved))

    assert pack.approx_download_mb == 24  # ceil((15,259,622 + 53,900 + 8,442,043) / 1e6)
    assert [comp.import_name for comp in pack.components] == ["xx_model", "pymorphy3", "pymorphy3_dicts_ru"]
    by_name = {comp.import_name: comp for comp in pack.components}
    assert by_name["pymorphy3"].universal.root_members == ()
    assert by_name["pymorphy3_dicts_ru"].universal.root_members == ("pymorphy3_dicts_ru-2.4.417150.4580142.dist-info/",)
    assert by_name["pymorphy3_dicts_ru"].universal.member_prefix == "pymorphy3_dicts_ru/"
    assert by_name["pymorphy3_dicts_ru"].sentinels == ("__init__.py",)
    with pytest.raises(SystemExit):
        pin.with_companion_wheels(model, ["pymorphy3==2.0.6"], ["dawg2-python"], fetch_json, read_top_level)
    with pytest.raises(SystemExit):
        pin.with_companion_wheels(model, ["pymorphy3"], [], fetch_json, read_top_level)


@pytest.mark.parametrize(
    "fixture", sorted((_ROOT / "tests" / "fixtures" / "language_packs").glob("*.resolved.json")), ids=lambda p: p.stem
)
def test_every_committed_manifest_is_the_generator_output(fixture):
    resolved = json.loads(fixture.read_text(encoding="utf-8"))
    manifest = _ROOT / "anki_miner" / "languages" / resolved["code"] / "pack.py"
    assert manifest.read_text(encoding="utf-8") == pin.render_manifest(resolved)
