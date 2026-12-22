"""Dependency-pack manifest for Korean mining.

kiwipiepy ships an abi3 wheel (built once against the stable ABI, so one
per-platform pin covers every CPython minor version — ``abi=None``). Its
compiled core sits at the WHEEL ROOT, not inside ``kiwipiepy/``:
``kiwipiepy/_wrap.py`` does ``import _kiwipiepy``, so ``_kiwipiepy.abi3.so``
(``.pyd`` on Windows) is declared as a ``root_members`` prefix and lands beside
the package dir in the pack root.

The engine refuses a model from another minor version and the two are pinned
together, so each component also carries its version as a root member (the
wheel's ``.dist-info``, the sdist's ``PKG-INFO``). A pack downloaded for an
older pin lacks that marker, counts as incomplete, and is offered for download
again. Bump the marker with the pin.
"""

from __future__ import annotations

from anki_miner.languages.pack_spec import ArtifactSpec, LanguagePack, PackComponent

#: The compiled core, and the version marker (module docstring).
_ENGINE_ROOT_MEMBERS = ("_kiwipiepy.", "kiwipiepy-0.26.0.dist-info/")

_KIWIPIEPY = PackComponent(
    import_name="kiwipiepy",
    required=True,
    sentinels=("__init__.py",),
    abi=None,
    per_platform={
        ("linux", "x86_64"): ArtifactSpec(
            # kiwipiepy-0.26.0-cp39-abi3-manylinux2014_x86_64.manylinux_2_17_x86_64.whl
            url=(
                "https://files.pythonhosted.org/packages/74/a7/"
                "c112c432e25d18abd023bcaaa714f6a79555d8b0a00cf7291212eac49027/"
                "kiwipiepy-0.26.0-cp39-abi3-manylinux2014_x86_64.manylinux_2_17_x86_64.whl"
            ),
            sha256="804aa5ccedc511a6ff636d16111e66787b34439e42f76ed465ddd34e4782dd0e",
            kind="wheel",
            member_prefix="kiwipiepy/",
            root_members=_ENGINE_ROOT_MEMBERS,
        ),
        ("linux", "aarch64"): ArtifactSpec(
            # kiwipiepy-0.26.0-cp39-abi3-manylinux2014_aarch64.manylinux_2_17_aarch64.whl
            url=(
                "https://files.pythonhosted.org/packages/ee/66/"
                "0af2f0282cc3a791bf38c947c15a0ca1be853e355e32785d38ff8d4e9fef/"
                "kiwipiepy-0.26.0-cp39-abi3-manylinux2014_aarch64.manylinux_2_17_aarch64.whl"
            ),
            sha256="cc70a9a9db2ace677fbcc8f3946091b3a38dc4a0a169d2058a0d4d1f8d558b01",
            kind="wheel",
            member_prefix="kiwipiepy/",
            root_members=_ENGINE_ROOT_MEMBERS,
        ),
        ("win32", "AMD64"): ArtifactSpec(
            # kiwipiepy-0.26.0-cp39-abi3-win_amd64.whl
            url=(
                "https://files.pythonhosted.org/packages/62/f3/"
                "d0199769bc8af5023cea2e510b41da47bf4dc212e5f4cea458dc60bc391f/"
                "kiwipiepy-0.26.0-cp39-abi3-win_amd64.whl"
            ),
            sha256="fbb1610b7757577e329cfc49af90607fd1ec43d888cbee2bc7fc031b1f0eade7",
            kind="wheel",
            member_prefix="kiwipiepy/",
            root_members=_ENGINE_ROOT_MEMBERS,
        ),
        ("darwin", "arm64"): ArtifactSpec(
            # kiwipiepy-0.26.0-cp39-abi3-macosx_11_0_arm64.whl
            url=(
                "https://files.pythonhosted.org/packages/85/91/"
                "4a13b328d26590d55c74d3fd13544be97f2e7eced077c0b8575c5ed0de8e/"
                "kiwipiepy-0.26.0-cp39-abi3-macosx_11_0_arm64.whl"
            ),
            sha256="0cfd606d5a27640bf232c2c3e55497974902c6539039b0c4e52274c48b1064c2",
            kind="wheel",
            member_prefix="kiwipiepy/",
            root_members=_ENGINE_ROOT_MEMBERS,
        ),
        ("darwin", "x86_64"): ArtifactSpec(
            # kiwipiepy-0.26.0-cp39-abi3-macosx_10_14_x86_64.whl
            url=(
                "https://files.pythonhosted.org/packages/c8/0c/"
                "4973fd94e50019aa52ba3d9a35ed33f235dd2ec1e0df886b799a70ccd0da/"
                "kiwipiepy-0.26.0-cp39-abi3-macosx_10_14_x86_64.whl"
            ),
            sha256="c34d30761784b8099143e86a2b804eb3b19d74eff3b9788594da0b0fe54dece6",
            kind="wheel",
            member_prefix="kiwipiepy/",
            root_members=_ENGINE_ROOT_MEMBERS,
        ),
    },
)

_KIWIPIEPY_MODEL = PackComponent(
    import_name="kiwipiepy_model",
    required=True,
    # The files Kiwi() cannot start without.
    sentinels=("sj.morph", "default.dict", "combiningRule.txt"),
    universal=ArtifactSpec(
        # kiwipiepy_model-0.26.0.tar.gz
        url=(
            "https://files.pythonhosted.org/packages/b2/a3/"
            "4c00792cd2317f844663783ed56c47da7aff7baf7c57fe8c2e93af77b187/"
            "kiwipiepy_model-0.26.0.tar.gz"
        ),
        sha256="79d1782ae762dba69e2379b311a705b2babfdb791a766d879800b2e5b534e9d4",
        kind="sdist",
        member_prefix="kiwipiepy_model-0.26.0/kiwipiepy_model/",
        root_members=("kiwipiepy_model-0.26.0/PKG-INFO",),
    ),
)

PACK = LanguagePack(
    code="ko",
    approx_download_mb=110,
    components=(_KIWIPIEPY, _KIWIPIEPY_MODEL),
)

__all__ = ["PACK"]
