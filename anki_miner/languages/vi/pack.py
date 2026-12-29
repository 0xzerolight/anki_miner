"""Dependency-pack manifest for Vietnamese mining.

Hand-written (the ko/zh shape), not generated: ``pin_language_pack.py runtime`` would resolve
underthesea's whole Requires-Dist (Click, tqdm, requests, PyYAML, huggingface-hub), while the
tokenize + tag path imports exactly four distributions. Proven with ``python3.12 -I -S`` and only
a pack root on ``sys.path`` (plan decision 5, pinned by ``test_vi_pack.py``): underthesea alone
dies on joblib, joblib 1.6 on cloudpickle (it no longer vendors it), and the four together
segment and tag with no other third-party import. Versions match the ``[vi]`` extra and the dev
venv, so a pack user and a pip user run the same engine.

underthesea's CRF models live inside its wheel (no HuggingFace download on this path). The
excludes drop what the path never imports: the torch/jax subtrees, the LLM-agent HTTP clients,
4.9 MB of address-mapping data and the models of the diacritics restorer and the tre-1 tagger.
Each optional import underthesea probes at import time then resolves to None instead of loading.
``utils/`` stays: since 9.6 the package ``__init__`` imports it through the diacritics restorer.
underthesea_core is a Rust extension with per-CPython wheels, pinned at the bundle's ABI like
opencc; its extension module sits inside its own package dir.
"""

from __future__ import annotations

from anki_miner.languages.pack_spec import ArtifactSpec, LanguagePack, PackComponent

#: Package-relative paths never extracted from the underthesea wheel (verified against 9.6.0).
UNDERTHESEA_EXCLUDES: tuple[str, ...] = (
    "address/",
    "agent/",
    "models/dependency_parser.py",
    "modules/",
    "pipeline/asr/",
    "pipeline/dependency_parse/",
    "pipeline/pos_tag/models/tre_1_20260131/",
    "pipeline/restore_diacritics/rd_model_2026_08_19.bin",
    "pipeline/translate/",
    "pipeline/tts/",
    "trainers/",
)

_UNDERTHESEA = PackComponent(
    import_name="underthesea",
    required=True,
    sentinels=(
        "__init__.py",
        "pipeline/word_tokenize/models/ws_crf_vlsp2013_20230727/models.bin",
        "pipeline/pos_tag/models/pos_crf_vlsp2013_20230303/models.bin",
    ),
    universal=ArtifactSpec(
        # underthesea-9.6.0-py3-none-any.whl (9,689,573 B)
        url=(
            "https://files.pythonhosted.org/packages/1c/9a/"
            "3cf8497c1c358a129829dc7107752b6f7ef12f5acc607dee2af9d944ae25/"
            "underthesea-9.6.0-py3-none-any.whl"
        ),
        sha256="b028ae8912b5cedfe6e61437af08e98fd41cc917581c63addc2ee5846060b17b",
        kind="wheel",
        member_prefix="underthesea/",
        exclude=UNDERTHESEA_EXCLUDES,
    ),
)

_UNDERTHESEA_CORE = PackComponent(
    import_name="underthesea_core",
    required=True,
    sentinels=("__init__.py",),
    abi=(3, 12),
    per_platform={
        ("linux", "x86_64"): ArtifactSpec(
            # underthesea_core-3.3.3-cp312-cp312-manylinux2014_x86_64.manylinux_2_17_x86_64.whl
            url=(
                "https://files.pythonhosted.org/packages/05/15/"
                "bbac8fb5a2290c8e1d3f3222adf0f92d88ed5e5a7b8eab57442c33cd7d99/"
                "underthesea_core-3.3.3-cp312-cp312-manylinux2014_x86_64.manylinux_2_17_x86_64.whl"
            ),
            sha256="646a1126105054c5113f7a670b2974aa8d5f261beaf4c866996d1a52820c9278",
            kind="wheel",
            member_prefix="underthesea_core/",
        ),
        ("linux", "aarch64"): ArtifactSpec(
            # underthesea_core-3.3.3-cp312-cp312-manylinux2014_aarch64.manylinux_2_17_aarch64.whl
            url=(
                "https://files.pythonhosted.org/packages/31/26/"
                "c12daf04e74acd78adb6d269e135afba5159bee5cb52030d58fa3292aafa/"
                "underthesea_core-3.3.3-cp312-cp312-manylinux2014_aarch64.manylinux_2_17_aarch64.whl"
            ),
            sha256="0dd6c3cbf749615a08b1559fc556ee047ed8c4c13d5681cf675ae24cb5d2cb27",
            kind="wheel",
            member_prefix="underthesea_core/",
        ),
        ("win32", "AMD64"): ArtifactSpec(
            # underthesea_core-3.3.3-cp312-cp312-win_amd64.whl
            url=(
                "https://files.pythonhosted.org/packages/0e/6b/"
                "7208580e7d85e6c8cda7eee3cb2ba6bbe2d0644ffdcd4897383ddd6e341d/"
                "underthesea_core-3.3.3-cp312-cp312-win_amd64.whl"
            ),
            sha256="46ffb3eb4cdc37cdea4dab951d26ec253479a3d45d704ca6ffa69ea723f78c02",
            kind="wheel",
            member_prefix="underthesea_core/",
        ),
        ("darwin", "arm64"): ArtifactSpec(
            # underthesea_core-3.3.3-cp312-cp312-macosx_11_0_arm64.whl
            url=(
                "https://files.pythonhosted.org/packages/07/05/"
                "25ffb75c70a753d0365a789f7b9dc8e6b486e251d84adf10b9820b497a8c/"
                "underthesea_core-3.3.3-cp312-cp312-macosx_11_0_arm64.whl"
            ),
            sha256="797f389c7d396decc0df2a48434fac9f8e4d0cd1c04b1deb346678ce0c9bf6dc",
            kind="wheel",
            member_prefix="underthesea_core/",
        ),
        ("darwin", "x86_64"): ArtifactSpec(
            # underthesea_core-3.3.3-cp312-cp312-macosx_10_12_x86_64.whl
            url=(
                "https://files.pythonhosted.org/packages/c9/7a/"
                "76e549cf7f911457dba3f8b745a3488fde9652ca00b6b9f276de86ef1a25/"
                "underthesea_core-3.3.3-cp312-cp312-macosx_10_12_x86_64.whl"
            ),
            sha256="168f1c661e918393c9ac57eaa4321ac8f0ede321ce2318eb72f4c58ad0cb40e6",
            kind="wheel",
            member_prefix="underthesea_core/",
        ),
    },
)

_JOBLIB = PackComponent(
    import_name="joblib",
    required=True,
    sentinels=("__init__.py",),
    universal=ArtifactSpec(
        # joblib-1.6.0-py3-none-any.whl
        url=(
            "https://files.pythonhosted.org/packages/18/53/"
            "84099323c2ec4be98d935f63c033ac4151ee83836ca1050ede3b3aadf155/"
            "joblib-1.6.0-py3-none-any.whl"
        ),
        sha256="3dbbf9f6e4b592a2357b854608e980fe6390d131d7a82f011a377ef2ebef7aba",
        kind="wheel",
        member_prefix="joblib/",
    ),
)

_CLOUDPICKLE = PackComponent(
    import_name="cloudpickle",
    required=True,
    sentinels=("__init__.py",),
    universal=ArtifactSpec(
        # cloudpickle-3.1.2-py3-none-any.whl
        url=(
            "https://files.pythonhosted.org/packages/88/39/"
            "799be3f2f0f38cc727ee3b4f1445fe6d5e4133064ec2e4115069418a5bb6/"
            "cloudpickle-3.1.2-py3-none-any.whl"
        ),
        sha256="9acb47f6afd73f60dc1df93bb801b472f05ff42fa6c84167d25cb206be1fbf4a",
        kind="wheel",
        member_prefix="cloudpickle/",
    ),
)

#: ceil((9,689,573 + 1,493,969 + 306,115 + 22,228) B / 1e6) = 12 (the largest core wheel).
PACK = LanguagePack(
    code="vi",
    approx_download_mb=12,
    components=(_UNDERTHESEA, _UNDERTHESEA_CORE, _JOBLIB, _CLOUDPICKLE),
)

__all__ = ["PACK", "UNDERTHESEA_EXCLUDES"]
