"""Tests for the shared frozen-bundle smoke runner."""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections import defaultdict
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: What a real bundle prints for `AnkiMiner version` (the bundle_smoke cli leg).
VERSION_ANSWER = (
    'if [ "${1:-}" = version ]; then '
    'echo \'{"event": "result", "schema": 1, "status": "success", "error": null, "app_version": "0"}\'; '
    "exit 0; fi\n"
)


def _write_executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is unavailable")
def test_clean_release_preflight_fetches_verified_libmpv_before_pyinstaller(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "anki_miner").mkdir()
    (repo / ".github").mkdir()
    shutil.copy2(PROJECT_ROOT / "scripts" / "release_preflight.sh", repo / "scripts" / "release_preflight.sh")
    (repo / "anki_miner" / "__init__.py").write_text('__version__ = "9.9.9"\n', encoding="utf-8")
    (repo / "requirements.lock").touch()
    (repo / "pyproject.toml").touch()
    (repo / "anki_miner.spec").touch()
    _write_executable(repo / "scripts" / "bundle_smoke.sh", "#!/usr/bin/env bash\nexit 0\n")

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_pip = tmp_path / "fake-pip"
    fake_pyinstaller = tmp_path / "fake-pyinstaller"
    _write_executable(fake_pip, "#!/usr/bin/env bash\nexit 0\n")
    _write_executable(
        fake_pyinstaller,
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'if [ "${1:-}" = "--version" ]; then echo 6.20.0; exit 0; fi\n'
        "test -f vendor/libmpv/libmpv.so.2\n"
        "mkdir -p dist/AnkiMiner\n",
    )
    _write_executable(
        fake_bin / "python3",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'if [ "${1:-}" = "-m" ] && [ "${2:-}" = "venv" ]; then\n'
        '  mkdir -p "$3/bin"\n'
        '  cp "$0" "$3/bin/python"\n'
        '  cp "$FAKE_PIP" "$3/bin/pip"\n'
        '  cp "$FAKE_PYINSTALLER" "$3/bin/pyinstaller"\n'
        "  exit 0\n"
        "fi\n"
        'case "$*" in\n'
        '  *"__version__"*) echo 9.9.9 ;;\n'
        "  *'[\"version\"]'*) echo test ;;\n"
        "esac\n",
    )
    _write_executable(
        fake_bin / "curl",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "out=''\n"
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "-o" ]; then out="$2"; shift 2; else shift; fi\n'
        "done\n"
        'mkdir -p "$(dirname "$out")"\n'
        ': > "$out"\n',
    )
    _write_executable(
        fake_bin / "sha256sum",
        '#!/usr/bin/env bash\nset -euo pipefail\ncat >> "$SHA_RECORD"\n',
    )
    # The preflight refuses to run without patchelf: it rewrites the vendored
    # ffmpeg/ffprobe rpath to $ORIGIN so they find the libav*/libsw* copies.
    _write_executable(fake_bin / "patchelf", "#!/usr/bin/env bash\nexit 0\n")
    _write_executable(
        fake_bin / "tar",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "archive=''\n"
        "dest=''\n"
        'while [ "$#" -gt 0 ]; do\n'
        '  case "$1" in\n'
        '    -C) dest="$2"; shift 2 ;;\n'
        "    -*) shift ;;\n"
        '    *) archive="$1"; shift ;;\n'
        "  esac\n"
        "done\n"
        'case "$archive" in\n'
        "  *ffmpeg*)\n"
        '    mkdir -p "$dest/pkg/bin" "$dest/pkg/lib"\n'
        '    touch "$dest/pkg/bin/ffmpeg" "$dest/pkg/bin/ffprobe"\n'
        '    touch "$dest/pkg/lib/libavcodec.so.62.28.101" "$dest/pkg/lib/libavutil.so.60.26.101"\n'
        '    ln -sf libavcodec.so.62.28.101 "$dest/pkg/lib/libavcodec.so.62"\n'
        '    ln -sf libavutil.so.60.26.101 "$dest/pkg/lib/libavutil.so.60"\n'
        "    ;;\n"
        '  *libmpv*) mkdir -p "$dest"; touch "$dest/libmpv.so.2" "$dest/Copyright" "$dest/SOURCES.txt" ;;\n'
        "esac\n",
    )

    sha_record = tmp_path / "sha-record.txt"
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
            "FAKE_PIP": str(fake_pip),
            "FAKE_PYINSTALLER": str(fake_pyinstaller),
            "SHA_RECORD": str(sha_record),
        }
    )
    result = subprocess.run(
        ["bash", "scripts/release_preflight.sh", "--clean", "--skip-package"],
        cwd=repo,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert (repo / "vendor" / "ffmpeg" / "libavcodec.so.62").is_file()
    assert not (repo / "vendor" / "ffmpeg" / "libavcodec.so.62.28.101").exists()
    assert (repo / "vendor" / "libmpv" / "libmpv.so.2").is_file()
    assert (repo / "licenses" / "libmpv" / "Copyright").is_file()
    assert (repo / "licenses" / "libmpv" / "SOURCES.txt").is_file()
    assert "772805894b606c28e9e0947e771198985c82544d1ea04d4e815f2960fa0318a4" in sha_record.read_text(encoding="utf-8")


def test_release_constraints_cover_direct_dependencies() -> None:
    project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    direct = {canonicalize_name(Requirement(raw).name) for raw in project["dependencies"]}
    pins: dict[str, list[str]] = defaultdict(list)
    for line in (PROJECT_ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([^\s;]+)", line.strip())
        if match:
            pins[canonicalize_name(match.group(1))].append(match.group(2))

    missing = direct - pins.keys()
    duplicates = {name: versions for name, versions in pins.items() if name in direct and len(versions) != 1}
    assert not missing, f"direct dependencies without exact release constraints: {sorted(missing)}"
    assert not duplicates, f"direct dependencies with duplicate release constraints: {duplicates}"


def test_local_audio_notice_is_declared_for_wheel_and_frozen_bundle() -> None:
    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    notice = "licenses/local-audio-yomichan/LICENSE"

    assert notice in pyproject["project"]["license-files"]
    assert '"licenses", "local-audio-yomichan"' in (PROJECT_ROOT / "anki_miner.spec").read_text(encoding="utf-8")
    assert notice in (PROJECT_ROOT / "scripts" / "check_wheel_assets.py").read_text(encoding="utf-8")


def test_bundle_smoke_pins_c_locale() -> None:
    script = (PROJECT_ROOT / "scripts" / "bundle_smoke.sh").read_text(encoding="utf-8")

    assert "\nexport LC_ALL=C\n" in script
    assert script.index("export LC_ALL=C") < script.index('DIST="${1:')


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is unavailable")
@pytest.mark.skipif(sys.platform == "win32", reason="the fake bundle is a Linux onedir of shebang scripts")
def test_bundle_smoke_uses_one_temporary_anki_miner_home(tmp_path: Path) -> None:
    dist = tmp_path / "dist" / "AnkiMiner"
    dist.mkdir(parents=True)
    record = tmp_path / "probe-homes.txt"
    caller_home = tmp_path / "caller-home"
    caller_home.mkdir()
    (caller_home / "sentinel").write_text("keep", encoding="utf-8")

    app = dist / "AnkiMiner"
    app.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'test -d "$ANKI_MINER_HOME"\n'
        'printf \'%s\\n\' "$ANKI_MINER_HOME" >> "$SMOKE_HOME_RECORD"\n'
        + VERSION_ANSWER
        + 'touch "$ANKI_MINER_HOME/probe-touch"\n'
        'if [ "${ANKI_MINER_ASR_VULKAN_PROBE:-}" = 1 ]; then\n'
        "  echo 0\n"
        'elif [ "${ANKI_MINER_ASR_CUDA_PROBE:-}" = 1 ]; then\n'
        "  echo 0\n"
        'elif [ "${ANKI_MINER_MPV_PROBE:-}" = 1 ]; then\n'
        "  echo MPV_PROBE_OK\n"
        "else\n"
        '  case "${ANKI_MINER_SMOKE:-}" in\n'
        "    youtube|asr|asr-absent|dictimport|whispercpp) echo BUNDLED_SMOKE_PASS ;;\n"
        "    *) exit 3 ;;\n"
        "  esac\n"
        "fi\n",
        encoding="utf-8",
    )
    app.chmod(0o755)

    ffmpeg = dist / "ffmpeg"
    ffmpeg.write_text(
        "#!/usr/bin/env bash\necho 'libmp3lame libopus libsvtav1 libwebp libwebp_anim'\n",
        encoding="utf-8",
    )
    ffmpeg.chmod(0o755)
    # The encoders leg also runs ffprobe: since the shared ffmpeg build it has
    # to resolve the libav*/libsw* libraries through its own rpath.
    _write_executable(dist / "ffprobe", "#!/usr/bin/env bash\nexit 0\n")
    for library in ("libggml-vulkan.so", "libggml-cpu.so", "libmpv.so.2"):
        (dist / library).touch()

    seed = tmp_path / "ytdlp-seed" / "bin"
    seed.mkdir(parents=True)
    (seed / "yt-dlp").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (seed / "yt-dlp.verified").write_text("0" * 64 + "\n", encoding="utf-8")

    env = os.environ.copy()
    env.update(
        {
            "ANKI_MINER_HOME": str(caller_home),
            "BUNDLE_SMOKE_YTDLP_SEED": str(tmp_path / "ytdlp-seed"),
            "BUNDLE_SMOKE_SKIP_ASR": "0",
            "BUNDLE_SMOKE_SKIP_MPV": "0",
            "BUNDLE_SMOKE_SKIP_WHISPERCPP": "0",
            "SMOKE_HOME_RECORD": str(record),
        }
    )
    env.pop("BUNDLE_SMOKE_GGML_MODEL", None)
    env.pop("BUNDLE_SMOKE_PACK_SEEDS", None)
    env.pop("BUNDLE_SMOKE_LANGS", None)

    result = subprocess.run(
        ["bash", str(PROJECT_ROOT / "scripts" / "bundle_smoke.sh"), str(dist)],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert "PASS dictimport" in result.stdout
    homes = record.read_text(encoding="utf-8").splitlines()
    # Eight app launches: youtube, asr-absent, dictimport, cli, the CUDA probe,
    # the Vulkan probe, whispercpp, mpv (the seeded legs skip without seeds).
    assert len(homes) == 8
    assert len(set(homes)) == 1
    assert homes[0] != str(caller_home)
    assert not Path(homes[0]).exists()
    assert not (caller_home / "probe-touch").exists()
    assert (caller_home / "sentinel").read_text(encoding="utf-8") == "keep"


def _write_smoke_dist(tmp_path: Path) -> Path:
    """A fake onedir whose AnkiMiner records ANKI_MINER_HOME and the seeded slot."""
    dist = tmp_path / "dist" / "AnkiMiner"
    dist.mkdir(parents=True)
    app = dist / "AnkiMiner"
    app.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'printf \'%s\\n\' "$ANKI_MINER_HOME" >> "$SMOKE_HOME_RECORD"\n'
        + VERSION_ANSWER
        + 'if [ "${ANKI_MINER_ASR_VULKAN_PROBE:-}" = 1 ]; then\n'
        "  echo 0\n"
        'elif [ "${ANKI_MINER_ASR_CUDA_PROBE:-}" = 1 ]; then\n'
        "  echo 0\n"
        'elif [ "${ANKI_MINER_MPV_PROBE:-}" = 1 ]; then\n'
        "  echo MPV_PROBE_OK\n"
        "else\n"
        '  case "${ANKI_MINER_SMOKE:-}" in\n'
        "    youtube)\n"
        '      test -x "$ANKI_MINER_HOME/bin/yt-dlp"\n'
        '      test -f "$ANKI_MINER_HOME/bin/yt-dlp.verified"\n'
        "      echo BUNDLED_SMOKE_PASS ;;\n"
        "    asr|asr-absent|dictimport|whispercpp) echo BUNDLED_SMOKE_PASS ;;\n"
        "    *) exit 3 ;;\n"
        "  esac\n"
        "fi\n",
        encoding="utf-8",
    )
    app.chmod(0o755)
    ffmpeg = dist / "ffmpeg"
    ffmpeg.write_text(
        "#!/usr/bin/env bash\necho 'libmp3lame libopus libsvtav1 libwebp libwebp_anim'\n",
        encoding="utf-8",
    )
    ffmpeg.chmod(0o755)
    # The encoders leg also runs ffprobe: since the shared ffmpeg build it has
    # to prove the second executable resolves its libraries too.
    _write_executable(dist / "ffprobe", "#!/usr/bin/env bash\nexit 0\n")
    for library in ("libggml-vulkan.so", "libggml-cpu.so", "libmpv.so.2"):
        (dist / library).touch()
    return dist


def _smoke_env(tmp_path: Path, record: Path, **extra: str) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "ANKI_MINER_HOME": str(tmp_path / "caller-home"),
            "BUNDLE_SMOKE_SKIP_ASR": "0",
            "BUNDLE_SMOKE_SKIP_MPV": "0",
            "BUNDLE_SMOKE_SKIP_WHISPERCPP": "0",
            "SMOKE_HOME_RECORD": str(record),
        }
    )
    env.pop("BUNDLE_SMOKE_GGML_MODEL", None)
    env.pop("BUNDLE_SMOKE_PACK_SEEDS", None)
    env.pop("BUNDLE_SMOKE_LANGS", None)
    env.update(extra)
    return env


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is unavailable")
def test_bundle_smoke_seeds_the_managed_ytdlp_before_the_youtube_leg(tmp_path: Path) -> None:
    """The bundle ships no yt-dlp: the youtube leg only runs on a seeded slot."""
    record = tmp_path / "probe-homes.txt"
    (tmp_path / "caller-home").mkdir()
    dist = _write_smoke_dist(tmp_path)
    seed = tmp_path / "ytdlp-seed" / "bin"
    seed.mkdir(parents=True)
    (seed / "yt-dlp").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (seed / "yt-dlp.verified").write_text("0" * 64 + "\n", encoding="utf-8")

    result = subprocess.run(
        ["bash", str(PROJECT_ROOT / "scripts" / "bundle_smoke.sh"), str(dist)],
        cwd=tmp_path,
        env=_smoke_env(tmp_path, record, BUNDLE_SMOKE_YTDLP_SEED=str(tmp_path / "ytdlp-seed")),
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASS youtube" in result.stdout
    assert "PASS cli" in result.stdout


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is unavailable")
def test_cli_leg_fails_when_version_prints_nothing(tmp_path: Path) -> None:
    """A bundle whose `version` writes no JSON to a captured stdout fails the release."""
    record = tmp_path / "probe-homes.txt"
    (tmp_path / "caller-home").mkdir()
    dist = _write_smoke_dist(tmp_path)
    app = dist / "AnkiMiner"
    app.write_text(
        app.read_text(encoding="utf-8").replace(VERSION_ANSWER, 'if [ "${1:-}" = version ]; then exit 0; fi\n'),
        encoding="utf-8",
    )
    seed = tmp_path / "ytdlp-seed" / "bin"
    seed.mkdir(parents=True)
    (seed / "yt-dlp").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (seed / "yt-dlp.verified").write_text("0" * 64 + "\n", encoding="utf-8")

    result = subprocess.run(
        ["bash", str(PROJECT_ROOT / "scripts" / "bundle_smoke.sh"), str(dist)],
        cwd=tmp_path,
        env=_smoke_env(tmp_path, record, BUNDLE_SMOKE_YTDLP_SEED=str(tmp_path / "ytdlp-seed")),
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode != 0
    assert "FAIL cli" in result.stdout


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is unavailable")
def test_bundle_smoke_skips_the_youtube_leg_without_a_seed(tmp_path: Path) -> None:
    """A failed seed fetch skips the leg loudly — it never reds a correct bundle."""
    record = tmp_path / "probe-homes.txt"
    (tmp_path / "caller-home").mkdir()
    dist = _write_smoke_dist(tmp_path)

    result = subprocess.run(
        ["bash", str(PROJECT_ROOT / "scripts" / "bundle_smoke.sh"), str(dist)],
        cwd=tmp_path,
        env=_smoke_env(tmp_path, record),
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "SKIP youtube" in result.stdout
    assert "PASS youtube" not in result.stdout
    assert "::warning::" in result.stdout


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is unavailable")
def test_bundle_smoke_skips_the_youtube_leg_on_an_empty_seed_dir(tmp_path: Path) -> None:
    """The updater creates <seed>/bin before it downloads, so an outage leaves it empty."""
    record = tmp_path / "probe-homes.txt"
    (tmp_path / "caller-home").mkdir()
    dist = _write_smoke_dist(tmp_path)
    (tmp_path / "ytdlp-seed" / "bin").mkdir(parents=True)

    result = subprocess.run(
        ["bash", str(PROJECT_ROOT / "scripts" / "bundle_smoke.sh"), str(dist)],
        cwd=tmp_path,
        env=_smoke_env(tmp_path, record, BUNDLE_SMOKE_YTDLP_SEED=str(tmp_path / "ytdlp-seed")),
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "SKIP youtube" in result.stdout
    assert "::warning::" in result.stdout


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is unavailable")
def test_bundle_smoke_skips_the_youtube_leg_without_a_receipt(tmp_path: Path) -> None:
    """A binary with no .verified receipt is one the resolver would refuse anyway."""
    record = tmp_path / "probe-homes.txt"
    (tmp_path / "caller-home").mkdir()
    dist = _write_smoke_dist(tmp_path)
    seed = tmp_path / "ytdlp-seed" / "bin"
    seed.mkdir(parents=True)
    (seed / "yt-dlp").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

    result = subprocess.run(
        ["bash", str(PROJECT_ROOT / "scripts" / "bundle_smoke.sh"), str(dist)],
        cwd=tmp_path,
        env=_smoke_env(tmp_path, record, BUNDLE_SMOKE_YTDLP_SEED=str(tmp_path / "ytdlp-seed")),
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "SKIP youtube" in result.stdout
    assert "::warning::" in result.stdout


def _qt_xcb_plugin() -> Path | None:
    """The installed PyQt6's real xcb platform plugin, or None off Linux."""
    spec = importlib.util.find_spec("PyQt6")
    if spec is None or not spec.submodule_search_locations:
        return None
    plugin = Path(next(iter(spec.submodule_search_locations))) / "Qt6" / "plugins" / "platforms" / "libqxcb.so"
    return plugin if plugin.is_file() else None


needs_qt_xcb_plugin = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("readelf") is None or _qt_xcb_plugin() is None,
    reason="needs bash, readelf and PyQt6's libqxcb.so",
)


def _write_xcb_plugin(dist: Path, *, bundle_deps: bool) -> list[str]:
    """Copy the real libqxcb.so into *dist*; touch its libxcb-* deps when asked."""
    plugin = _qt_xcb_plugin()
    assert plugin is not None
    platforms = dist / "_internal" / "PyQt6" / "Qt6" / "plugins" / "platforms"
    platforms.mkdir(parents=True)
    shutil.copy2(plugin, platforms / "libqxcb.so")
    dynamic = subprocess.run(["readelf", "-d", str(plugin)], check=True, capture_output=True, text=True).stdout
    deps = re.findall(r"\(NEEDED\).*\[(libxcb-[^\]]+)\]", dynamic)
    if bundle_deps:
        for soname in deps:
            (dist / "_internal" / soname).touch()
    return deps


def _run_bundle_smoke(tmp_path: Path, dist: Path) -> subprocess.CompletedProcess[str]:
    (tmp_path / "caller-home").mkdir()
    return subprocess.run(
        ["bash", str(PROJECT_ROOT / "scripts" / "bundle_smoke.sh"), str(dist)],
        cwd=tmp_path,
        env=_smoke_env(tmp_path, tmp_path / "probe-homes.txt"),
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )


@needs_qt_xcb_plugin
def test_xcb_leg_fails_when_a_qt_xcb_plugin_dep_is_not_bundled(tmp_path: Path) -> None:
    """v3.5.0 shipped without libxcb-cursor & co. and aborted on X11 hosts lacking them."""
    dist = _write_smoke_dist(tmp_path)
    deps = _write_xcb_plugin(dist, bundle_deps=False)
    assert "libxcb-cursor.so.0" in deps

    result = _run_bundle_smoke(tmp_path, dist)

    assert result.returncode != 0
    assert "FAIL xcb" in result.stdout
    assert "libxcb-cursor.so.0" in result.stdout
    assert "BUNDLE_SMOKE_FAILED: xcb" in result.stdout


@needs_qt_xcb_plugin
def test_xcb_leg_passes_when_every_qt_xcb_plugin_dep_is_bundled(tmp_path: Path) -> None:
    dist = _write_smoke_dist(tmp_path)
    _write_xcb_plugin(dist, bundle_deps=True)

    result = _run_bundle_smoke(tmp_path, dist)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASS xcb" in result.stdout


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is unavailable")
def test_xcb_leg_skips_a_bundle_without_the_qt_xcb_plugin(tmp_path: Path) -> None:
    """Windows and macOS bundles have no libqxcb.so: nothing to check."""
    dist = _write_smoke_dist(tmp_path)

    result = _run_bundle_smoke(tmp_path, dist)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "SKIP xcb" in result.stdout


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is unavailable")
@pytest.mark.parametrize(
    ("unresolved", "passes"),
    [
        ("libgomp-d46f9225.so.1.0.0", False),
        # The host driver's Vulkan loader, legitimately absent on a GPU-less runner.
        ("libvulkan.so.1", True),
    ],
)
def test_whispercpp_leg_resolves_ggml_modules_without_ld_library_path(
    tmp_path: Path, unresolved: str, passes: bool
) -> None:
    """3.10/3.11 shipped libggml-cpu where its rpath pointed nowhere (issue #144).

    The bootloader's LD_LIBRARY_PATH reached stray copies and hid it, so this ldd
    resolves the lib only while LD_LIBRARY_PATH is set, like the real bundle did.
    """
    dist = _write_smoke_dist(tmp_path)
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    _write_executable(
        fake_bin / "ldd",
        "#!/usr/bin/env bash\n"
        'case "$1" in *libggml-cpu.so) ;; *) exit 0 ;; esac\n'
        'if [ -n "${LD_LIBRARY_PATH:-}" ]; then\n'
        f'  printf "\\t{unresolved} => %s/{unresolved}\\n" "$LD_LIBRARY_PATH"\n'
        "else\n"
        f'  printf "\\t{unresolved} => not found\\n"\n'
        "fi\n",
    )
    (tmp_path / "caller-home").mkdir()

    result = subprocess.run(
        ["bash", str(PROJECT_ROOT / "scripts" / "bundle_smoke.sh"), str(dist)],
        cwd=tmp_path,
        env=_smoke_env(
            tmp_path,
            tmp_path / "probe-homes.txt",
            PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            LD_LIBRARY_PATH=str(tmp_path / "bundle-internal"),
        ),
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    if passes:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "PASS whispercpp-vulkan" in result.stdout
    else:
        assert result.returncode != 0
        assert "FAIL whispercpp-vulkan" in result.stdout
        assert f"{unresolved} => not found" in result.stdout


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is unavailable")
@pytest.mark.skipif(shutil.which("awk") is None, reason="awk is unavailable")
def test_smoke_graph_matches_build_trim_concat_graph(tmp_path: Path) -> None:
    """The smoke's awk generator must emit exactly what the app emits.

    bundle_smoke.sh runs against a built bundle with only shell tooling, so it
    rebuilds the condense graph in awk instead of importing ``build_trim_concat_graph``.
    That duplication is only safe while the two agree byte-for-byte — this pins it.
    """
    from anki_miner.services.audio_condenser import build_trim_concat_graph

    dist = tmp_path / "dist" / "AnkiMiner"
    dist.mkdir(parents=True)
    captured = tmp_path / "captured-graph.txt"

    app = dist / "AnkiMiner"
    app.write_text("#!/usr/bin/env bash\nexit 3\n", encoding="utf-8")
    app.chmod(0o755)

    # Fake ffmpeg: echo the encoder list, and copy any -/filter:a payload
    # out so the test can compare the graph the script actually generated.
    ffmpeg = dist / "ffmpeg"
    ffmpeg.write_text(
        "#!/usr/bin/env bash\n"
        "prev=''\n"
        'for arg in "$@"; do\n'
        '  if [ "$prev" = "-/filter:a" ]; then cp "$arg" "$SMOKE_GRAPH_RECORD"; fi\n'
        '  prev="$arg"\n'
        "done\n"
        "echo 'libmp3lame libopus libsvtav1 libwebp libwebp_anim'\n",
        encoding="utf-8",
    )
    ffmpeg.chmod(0o755)
    _write_executable(dist / "ffprobe", "#!/usr/bin/env bash\nexit 0\n")
    for library in ("libggml-vulkan.so", "libggml-cpu.so", "libmpv.so.2"):
        (dist / library).touch()

    env = os.environ.copy()
    env.pop("LC_ALL", None)
    env.update(
        {
            "BUNDLE_SMOKE_SKIP_ASR": "1",
            "BUNDLE_SMOKE_SKIP_MPV": "1",
            "BUNDLE_SMOKE_SKIP_WHISPERCPP": "1",
            "BUNDLE_SMOKE_GRAPH_TERMS": "125",
            "LC_NUMERIC": "es_ES.UTF-8",
            "SMOKE_GRAPH_RECORD": str(captured),
            "SMOKE_HOME_RECORD": str(tmp_path / "homes.txt"),
        }
    )
    env.pop("BUNDLE_SMOKE_GGML_MODEL", None)
    env.pop("BUNDLE_SMOKE_PACK_SEEDS", None)
    env.pop("BUNDLE_SMOKE_LANGS", None)

    subprocess.run(
        ["bash", str(PROJECT_ROOT / "scripts" / "bundle_smoke.sh"), str(dist)],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert captured.exists(), "smoke never handed a filter script to ffmpeg"
    expected = build_trim_concat_graph([(i * 2000, i * 2000 + 1000) for i in range(125)])
    assert captured.read_text(encoding="utf-8") == expected


class TestAvailableImpersonateTargets:
    """The bundled smoke's curl_cffi gate (anki_miner/gui/app.py).

    Captured from a real ``yt-dlp --list-impersonate-targets`` run against a
    pip-installed yt-dlp, which has no curl_cffi — the exact shape a vendored
    zipapp asset would produce, and the shape the gate exists to reject.
    """

    NO_CURL_CFFI = (
        "[info] Available impersonate targets\n"
        "Client    OS   Source\n"
        "--------------------------------------------\n"
        "Tor       -    curl_cffi>=0.11 (unavailable)\n"
        "Edge      -    curl_cffi (unavailable)\n"
        "Firefox   -    curl_cffi>=0.10 (unavailable)\n"
        "Safari    -    curl_cffi (unavailable)\n"
        "Chrome    -    curl_cffi (unavailable)\n"
    )

    WITH_CURL_CFFI = (
        "[info] Available impersonate targets\n"
        "Client    OS   Source\n"
        "--------------------------------------------\n"
        "chrome-110 windows-10 curl_cffi\n"
        "safari-15.5 macos-12 curl_cffi\n"
        "Tor       -    curl_cffi>=0.11 (unavailable)\n"
    )

    def test_no_curl_cffi_yields_nothing(self) -> None:
        """The banner must not survive the filter — "unavailable" is not in "Available"."""
        from anki_miner.gui.app import available_impersonate_targets

        assert available_impersonate_targets(self.NO_CURL_CFFI) == []

    def test_usable_targets_are_returned(self) -> None:
        from anki_miner.gui.app import available_impersonate_targets

        rows = available_impersonate_targets(self.WITH_CURL_CFFI)
        assert [row.split()[0] for row in rows] == ["chrome-110", "safari-15.5"]

    def test_empty_output_yields_nothing(self) -> None:
        from anki_miner.gui.app import available_impersonate_targets

        assert available_impersonate_targets("") == []
