#!/usr/bin/env bash
# Shared bundled-smoke runner — single source of truth for release.yml AND the
# local release_preflight.sh. Given a PyInstaller onedir (e.g. dist/AnkiMiner)
# or the macOS .app (dist/AnkiMiner.app),
# run the three bundle-validation smokes the release asserts and fail closed on
# any miss. Keep this in lock-step with the smokes documented in release.yml;
# both call this script so they cannot drift.
#
# Usage: scripts/bundle_smoke.sh <dist_dir>     # e.g. dist/AnkiMiner, dist/AnkiMiner.app
#
# Smokes (all headless via QT_QPA_PLATFORM=offscreen; none touch the network):
#   1. youtube   ANKI_MINER_SMOKE=youtube                  -> BUNDLED_SMOKE_PASS
#                 (needs a seed under BUNDLE_SMOKE_YTDLP_SEED)
#   2a. asr-absent ANKI_MINER_SMOKE=asr-absent               -> BUNDLED_SMOKE_PASS
#                  (bare bundle: every ASR pack package must be absent)
#   2. asr       ANKI_MINER_SMOKE=asr  HF_HUB_OFFLINE=1     -> BUNDLED_SMOKE_PASS
#                 needs the pack seed under BUNDLE_SMOKE_PACK_SEEDS/asr (the
#                 engine is an in-app download, not bundle content); without one
#                 the leg skips.
#   2h. cuda-probe ANKI_MINER_ASR_CUDA_PROBE=1 (within 15 s)  -> one integer, BUNDLED_CUDA_PROBE_PASS
#                 (the frozen re-exec route of the Settings CUDA count; no seed, no GPU)
#   2g. videoocr ANKI_MINER_SMOKE=videoocr                 -> BUNDLED_SMOKE_PASS
#                 needs the onnxruntime pack + OCR models under
#                 BUNDLE_SMOKE_PACK_SEEDS/videoocr; without them the leg skips.
#   2b. dictimport ANKI_MINER_SMOKE=dictimport               -> BUNDLED_SMOKE_PASS
#                 (a dictionary import's worker pool runs in the frozen app)
#   2e. cli      "$APP" version (stdout captured)            -> "status": "success"
#                 proves the windowed exe writes JSON to a caller's pipe (fd 1)
#   2c. mpv      ANKI_MINER_MPV_PROBE=1                     -> MPV_PROBE_OK
#   2f. xcb      libqxcb.so's libxcb-* NEEDED all bundled    -> PASS xcb
#                 (file-only, no app run; SKIP without a libqxcb.so)
#   2d. language  ANKI_MINER_SMOKE=<code> (opt-in: BUNDLE_SMOKE_LANGS) -> BUNDLED_SMOKE_PASS
#                 each leg needs a pack seed under BUNDLE_SMOKE_PACK_SEEDS/<code>
#                 (engines are in-app downloads, not bundle content); without one
#                 the leg skips.
#   3. ffmpeg    bundled ffmpeg has the required encoders   -> encoders present
set -euo pipefail
export LC_ALL=C

DIST="${1:?Usage: bundle_smoke.sh <dist_dir> (e.g. dist/AnkiMiner)}"
if [ ! -d "$DIST" ]; then
  echo "::error::dist dir not found: $DIST" >&2
  exit 2
fi

# Locate the app binary at the onedir root (AnkiMiner / AnkiMiner.exe), or, when
# handed the macOS .app, inside Contents/MacOS. $DIST stays the bundle root
# either way so the find-based probes below still sweep the whole tree.
APP=""
for cand in "$DIST/AnkiMiner" "$DIST/AnkiMiner.exe" "$DIST/Contents/MacOS/AnkiMiner"; do
  [ -f "$cand" ] && APP="$cand" && break
done
if [ -z "$APP" ]; then
  echo "::error::AnkiMiner binary not found in $DIST" >&2
  ls -la "$DIST" >&2 || true
  exit 2
fi
echo "App binary: $APP"

SMOKE_HOME="$(mktemp -d)"
cleanup_smoke_home() {
  if [ -n "${SMOKE_HOME:-}" ] && [ -d "$SMOKE_HOME" ]; then
    rm -rf -- "$SMOKE_HOME"
  fi
}
trap cleanup_smoke_home EXIT
export ANKI_MINER_HOME="$SMOKE_HOME"

FAILED=()

# --- 1. YouTube smoke: the app-managed yt-dlp resolves and runs ---------------
# The bundle ships no yt-dlp — it is an in-app download into ANKI_MINER_HOME/bin/
# (anki_miner/services/ytdlp_updater.py) — so the smoke has to be handed one.
# BUNDLE_SMOKE_YTDLP_SEED points at a seed home filled by
# scripts/fetch_ytdlp_seed.py, which drives the app's OWN updater against a
# pinned release: the binary AND the .verified receipt the resolver requires.
# Same fail-open shape as the language seeds: no seed means the FETCH did not
# happen, which must skip the leg loudly rather than red a release over a bundle
# that is correct. RUNNER_TEMP is a backslash path on Windows and this runs under
# bash everywhere, so normalise the separators before testing the directory.
#
# Guarded on the FILES, not the directory: the updater creates <seed>/bin and its
# staging temp file before the first byte arrives, so a failed fetch leaves an
# empty bin/ behind and a directory test would run the leg with nothing seeded.
echo "=== smoke: youtube ==="
YTDLP_SEED="${BUNDLE_SMOKE_YTDLP_SEED:-}"
YTDLP_SEED="${YTDLP_SEED//\\//}"
YTDLP_SEED_BIN=""
if [ -n "$YTDLP_SEED" ]; then
  for name in yt-dlp yt-dlp.exe; do
    if [ -f "$YTDLP_SEED/bin/$name" ] && [ -f "$YTDLP_SEED/bin/$name.verified" ]; then
      YTDLP_SEED_BIN="$YTDLP_SEED/bin/$name"
      break
    fi
  done
fi
if [ -n "$YTDLP_SEED_BIN" ]; then
  echo "Seeding the app-managed yt-dlp from $YTDLP_SEED/bin"
  mkdir -p "$ANKI_MINER_HOME/bin"
  cp -R "$YTDLP_SEED/bin/." "$ANKI_MINER_HOME/bin/"
  chmod +x "$ANKI_MINER_HOME"/bin/yt-dlp* 2>/dev/null || true
  if ANKI_MINER_SMOKE=youtube QT_QPA_PLATFORM=offscreen "$APP" 2>&1 | tee smoke_youtube.log \
    && grep -q "BUNDLED_SMOKE_PASS" smoke_youtube.log; then
    echo "PASS youtube"
  else
    echo "FAIL youtube"
    FAILED+=("youtube")
  fi
else
  echo "::warning::no yt-dlp binary + .verified receipt under BUNDLE_SMOKE_YTDLP_SEED — yt-dlp was not fetched, so the youtube leg cannot run"
  echo "SKIP youtube"
fi
echo

# --- 2a. ASR bare-bundle smoke: every engine-pack package is ABSENT ------------
# The CTranslate2 stack (faster_whisper, ctranslate2, av, ...) ships as the ASR
# engine pack (anki_miner/services/asr/asr_pack.py) and anki_miner.spec excludes
# each of its packages at Analysis time. This leg runs the frozen binary in an
# EMPTY home and asserts find_spec is None for every one of them: the guard
# against the PYZ-halves failure (release.yml, .deb step) where a package
# stripped after the build kept its pure-Python half in the PYZ, find_spec lied,
# and the app offered a Download button that could never work. Needs no seed and
# no [asr] extra, so it runs on every leg and is never skipped.
echo "=== smoke: asr-absent ==="
if ANKI_MINER_SMOKE=asr-absent QT_QPA_PLATFORM=offscreen "$APP" 2>&1 | tee smoke_asr_absent.log \
  && grep -q "BUNDLED_SMOKE_PASS" smoke_asr_absent.log; then
  # Marker read by scripts/release_dryrun.sh: printed ONLY on the ran-and-passed path.
  echo "BUNDLED_ASR_ABSENT_PASS"
  echo "PASS asr-absent"
else
  echo "FAIL asr-absent"
  FAILED+=("asr-absent")
fi
echo

# --- 2b. Dictionary import worker pool -----------------------------------------
# A desktop dictionary import renders term banks in spawned worker processes.
# In a frozen bundle each worker re-runs this executable, and PyInstaller's
# freeze_support (top of gui/launch.py) must turn it into a worker rather than a
# second app. Needs no seed, so it runs on every leg and is never skipped.
echo "=== smoke: dictimport ==="
if ANKI_MINER_SMOKE=dictimport QT_QPA_PLATFORM=offscreen "$APP" 2>&1 | tee smoke_dictimport.log \
  && grep -q "BUNDLED_SMOKE_PASS" smoke_dictimport.log; then
  echo "PASS dictimport"
else
  echo "FAIL dictimport"
  FAILED+=("dictimport")
fi
echo

# --- 2e. CLI: the bundle answers `version` on a captured stdout ---------------
# A console=False Windows exe has no sys.stdout; the command line writes fd 1
# directly (anki_miner/cli/events.py). This leg is the proof, on every release
# platform, that other tools can read an installed Anki Miner's JSON output.
# Needs no seed, so it is never skipped.
echo "=== smoke: cli ==="
if "$APP" version > smoke_cli.log 2> smoke_cli.err \
  && grep -q '"status": "success"' smoke_cli.log; then
  echo "PASS cli"
else
  echo "FAIL cli"
  cat smoke_cli.log smoke_cli.err || true
  FAILED+=("cli")
fi
echo

# --- 2. ASR seeded smoke: the engine runs FROM the pack (no download) ----------
# The seed under BUNDLE_SMOKE_PACK_SEEDS/asr is what the app's own installer
# would download (scripts/fetch_language_pack_seeds.py); it is copied into the
# isolated home's asr_pack/, which app.main() appends to sys.path before the
# dispatch. Same fail-open shape as the language legs: no seed means the FETCH
# did not happen (PyPI outage), which skips loudly rather than reds a release
# over a correct bundle. BUNDLE_SMOKE_SKIP_ASR=1 is the explicit escape hatch.
echo "=== smoke: asr ==="
if [ "${BUNDLE_SMOKE_SKIP_ASR:-}" = "1" ]; then
  echo "SKIP asr (BUNDLE_SMOKE_SKIP_ASR=1)"
else
  # RUNNER_TEMP is a backslash path on Windows (D:\a\_temp) and this runs under
  # bash on every OS; normalise the separators or the seed silently goes unfound.
  ASR_SEED="${BUNDLE_SMOKE_PACK_SEEDS:-}"
  ASR_SEED="${ASR_SEED//\\//}/asr"
  if [ -n "${BUNDLE_SMOKE_PACK_SEEDS:-}" ] && [ -d "$ASR_SEED" ]; then
    echo "Seeding the ASR engine pack from $ASR_SEED"
    cp -R "$ASR_SEED" "$ANKI_MINER_HOME/asr_pack"
    if ANKI_MINER_SMOKE=asr HF_HUB_OFFLINE=1 QT_QPA_PLATFORM=offscreen "$APP" 2>&1 | tee smoke_asr.log \
      && grep -q "BUNDLED_SMOKE_PASS" smoke_asr.log; then
      # Marker read by scripts/release_dryrun.sh: printed ONLY on the
      # ran-and-passed path; "SKIP asr" below only on skip. That gate is what
      # keeps a fell-open seed from turning into a green release with no ASR
      # proof on any leg.
      echo "BUNDLED_ASR_PACK_PASS"
      echo "PASS asr"
    else
      echo "FAIL asr"
      FAILED+=("asr")
    fi
  else
    echo "::warning::no asr seed under BUNDLE_SMOKE_PACK_SEEDS — the ASR engine pack was not fetched, so the seeded asr leg cannot run"
    echo "SKIP asr"
  fi
fi
echo

# --- 2h. CUDA device-count probe: the frozen re-exec route answers ------------
# Settings -> Subtitles counts CUDA devices in a child process
# (_engine.cuda_device_count_isolated): a frozen bundle re-runs itself with
# ANKI_MINER_ASR_CUDA_PROBE=1, which app.main() routes into _cuda_probe before
# any Qt init. A broken route starts a GUI instead, the app's own 15 s timeout
# reads that as 0 devices, and every user silently loses CUDA in Settings; no
# source run can see it, only this leg. Same 15 s bound as the app, polled with
# kill -0 because stock macOS has no GNU timeout. After the seeded asr leg on
# purpose: with the seed in the home the child imports ctranslate2 from the
# pack; without one the import fails and the child still prints 0. Needs no
# seed and no GPU (0 on hosted runners), so it runs on every leg and is never
# skipped.
echo "=== smoke: cuda-probe ==="
CUDA_PROBE_OK=0
ANKI_MINER_ASR_CUDA_PROBE=1 QT_QPA_PLATFORM=offscreen "$APP" >cuda_probe.out 2>cuda_probe_err.log &
CUDA_PROBE_PID=$!
CUDA_PROBE_DEADLINE=$((SECONDS + 15))
while kill -0 "$CUDA_PROBE_PID" 2>/dev/null && [ "$SECONDS" -lt "$CUDA_PROBE_DEADLINE" ]; do
  sleep 0.2
done
if kill -0 "$CUDA_PROBE_PID" 2>/dev/null; then
  kill "$CUDA_PROBE_PID" 2>/dev/null || true
  wait "$CUDA_PROBE_PID" 2>/dev/null || true
  echo "::error::the CUDA probe was still running after 15 s: the frozen app started instead of answering ANKI_MINER_ASR_CUDA_PROBE"
elif wait "$CUDA_PROBE_PID"; then
  CUDA_PROBE_OUT=$(tr -d '[:space:]' <cuda_probe.out)
  if printf '%s' "$CUDA_PROBE_OUT" | grep -Eq '^[0-9]+$'; then
    echo "CUDA device-count probe returned an integer: $CUDA_PROBE_OUT (0 expected on GPU-less runners)"
    CUDA_PROBE_OK=1
  else
    echo "::error::the CUDA probe did not print a single integer device count: '$CUDA_PROBE_OUT'"
  fi
else
  echo "::error::the CUDA probe exited nonzero; its contract is exit 0 and one integer"
fi
if [ "$CUDA_PROBE_OK" = "1" ]; then
  # Marker the integration gate reads from every build leg's log: printed ONLY
  # on the ran-and-passed path.
  echo "BUNDLED_CUDA_PROBE_PASS"
  echo "PASS cuda-probe"
else
  cat cuda_probe_err.log >&2 || true
  echo "FAIL cuda-probe"
  FAILED+=("cuda-probe")
fi
echo

# --- 2g. Video OCR seeded smoke: onnxruntime from the pack reads real text -----
echo "=== smoke: videoocr ==="
# Seeded like asr: the onnxruntime pack + the two OCR models, run in-process by the
# frozen app. No seed = SKIP (fail-open), so a seedless run keeps its app-invocation count.
OCR_SEED="${BUNDLE_SMOKE_PACK_SEEDS:-}"
OCR_SEED="${OCR_SEED//\\//}/videoocr"
# Guarded on the FILES, not the directories: both installers mkdir their root before
# the first byte, so a transport failure mid-seed leaves empty dirs (same trap as yt-dlp above).
if [ -n "${BUNDLE_SMOKE_PACK_SEEDS:-}" ] \
  && [ -f "$OCR_SEED/onnx_pack/onnxruntime/__init__.py" ] \
  && [ -f "$OCR_SEED/ocr_models/meiki.text.detect.v0.1.960x544.onnx" ] \
  && [ -f "$OCR_SEED/ocr_models/meiki.text.rec.v0.960x32.onnx" ]; then
  echo "Seeding the Video OCR engine from $OCR_SEED"
  cp -R "$OCR_SEED/onnx_pack" "$ANKI_MINER_HOME/onnx_pack"
  cp -R "$OCR_SEED/ocr_models" "$ANKI_MINER_HOME/ocr_models"
  if ANKI_MINER_SMOKE=videoocr QT_QPA_PLATFORM=offscreen "$APP" 2>&1 | tee smoke_videoocr.log \
    && grep -q "BUNDLED_SMOKE_PASS" smoke_videoocr.log; then
    # Marker read by scripts/release_dryrun.sh: printed ONLY on the ran-and-passed path.
    echo "BUNDLED_VIDEO_OCR_PASS"
    echo "PASS videoocr"
  else
    echo "FAIL videoocr"
    FAILED+=("videoocr")
  fi
else
  echo "::warning::no videoocr seed under BUNDLE_SMOKE_PACK_SEEDS — the Video OCR leg cannot run"
  echo "SKIP videoocr"
fi
echo

# --- 2b. whisper.cpp (pywhispercpp Vulkan) IMPORT/LOADABILITY gate -------------
# IMPORT/LOADABILITY ONLY. This proves the from-source Vulkan pywhispercpp wheel
# replaced the CPU wheel and was collected into the frozen tree, and that the
# bundled binary can load the ggml/whisper native chain far enough to return an
# integer Vulkan device count. It proves NOTHING about Vulkan transcription: the
# CI runners have no GPU, so the device count is expected to be 0 (CPU fallback)
# and a real GPU transcription pass can only be validated manually on hardware.
#
# Four cheap, GPU-free assertions, all fail-closed (the (c) decode is GPU-free by
# construction — it forces the CPU backend on a GPU-less runner):
#   (a) the ggml-vulkan backend MODULE is present in the bundle (libggml-vulkan*
#       on Linux / ggml-vulkan*.dll on Windows). Its presence is what makes
#       _engine.whisper_cpp_available() report a GPU-capable build; if the wheel
#       replacement or the hook collection silently failed, this lib is missing
#       and the bundle would be a CPU-only build masquerading as Vulkan.
#   (a2) the ggml-cpu backend MODULE is present (libggml-cpu* / ggml-cpu.dll). It
#       is a separate GGML_BACKEND_DL module (NOT compiled into libggml-base);
#       absent means whisper.cpp cannot fall back to CPU when no Vulkan device
#       exists (DEFECT 2). File-presence only, no Model creation.
#   (a3) Linux only: both modules resolve their bundled NEEDED libs through their
#       own rpath, checked by ldd with LD_LIBRARY_PATH unset. (b) and (c) cannot
#       see this: the bootloader puts _internal on LD_LIBRARY_PATH, which hid
#       modules collected where their rpath points nowhere (issue #144).
#   (b) the frozen binary's hidden Vulkan probe (ANKI_MINER_ASR_VULKAN_PROBE=1,
#       app.main routes it to _vulkan_probe before any Qt init) runs the cold
#       ctypes load of ggml-vulkan in a child and prints the device count — a
#       single integer on stdout, exit 0. This is exactly the value
#       _engine.vulkan_device_count() parses, so a clean integer here is the
#       "isinstance(vulkan_device_count(), int)" loadability gate.
#   (c) the frozen binary actually `import pywhispercpp.model`s (via
#       ANKI_MINER_SMOKE=whispercpp -> _run_whispercpp_bundled_smoke, which calls
#       get_whisper_cpp_model_cls()). This is the REAL runtime import path the
#       Vulkan engine takes — pywhispercpp.model pulls pywhispercpp.constants
#       (-> platformdirs) and pywhispercpp.utils (-> requests, tqdm) at module
#       load. Neither (a) the filesystem find nor (b) the ctypes probe imports
#       pywhispercpp.model, so only (c) catches a transitive runtime dep missing
#       from the bundle env (e.g. platformdirs not installed) or a frozen
#       find_spec.origin failure. When BUNDLE_SMOKE_GGML_MODEL points at a ggml
#       acoustic file, (c) ALSO constructs a Model + runs a minimal CPU-backend
#       decode — the only assertion that catches DEFECT 1 (no ggml_backend_load_all
#       -> SIGABRT) and DEFECT 2's runtime effect (no CPU fallback). With no model
#       set, (c) is IMPORT/LOADABILITY ONLY — no GPU, no decode.
#
# Skipped on macOS (BOTH arm64 and Intel): macOS stays on the CT2/Metal path and
# ships no Vulkan pywhispercpp wheel, so none of these assertions apply. Set
# BUNDLE_SMOKE_SKIP_WHISPERCPP=1 on the macOS builds.
echo "=== smoke: whispercpp-vulkan (import/loadability only — NOT a GPU test) ==="
if [ "${BUNDLE_SMOKE_SKIP_WHISPERCPP:-}" = "1" ]; then
  echo "SKIP whispercpp-vulkan (BUNDLE_SMOKE_SKIP_WHISPERCPP=1 — macOS CT2/Metal build)"
else
  WHISPERCPP_OK=1
  # (a) ggml-vulkan backend MODULE present in the frozen tree.
  VK_LIB=""
  for pat in 'libggml-vulkan*.so*' 'ggml-vulkan*.dll' 'libggml-vulkan*.dylib'; do
    VK_LIB=$(find "$DIST" -type f -name "$pat" | head -1)
    [ -n "$VK_LIB" ] && break
  done
  if [ -z "$VK_LIB" ]; then
    echo "::error::ggml-vulkan backend lib not found under $DIST — Vulkan pywhispercpp wheel was not bundled (wheel replacement or hook collection failed)"
    find "$DIST" -name 'libggml*' -o -name 'ggml*.dll' 2>/dev/null | head -20 || true
    WHISPERCPP_OK=0
  else
    echo "Found ggml-vulkan backend lib: $VK_LIB"
  fi
  # (a2) ggml-cpu backend MODULE present — the CPU-fallback backend, a separate
  # GGML_BACKEND_DL module (NOT compiled into libggml-base). Required so
  # whisper.cpp can fall back to CPU when no Vulkan device exists (e.g. GPU-less
  # runners) and for non-offloaded ops. Absent = DEFECT 2 regressed (first Model
  # creation aborts / cannot fall back). File-presence only; no Model creation.
  CPU_LIB=""
  for pat in 'libggml-cpu*.so*' 'ggml-cpu*.dll' 'libggml-cpu*.dylib'; do
    CPU_LIB=$(find "$DIST" -type f -name "$pat" | head -1)
    [ -n "$CPU_LIB" ] && break
  done
  if [ -z "$CPU_LIB" ]; then
    echo "::error::ggml-cpu backend lib not found under $DIST — CPU fallback backend not bundled (DEFECT 2)"
    find "$DIST" -name 'libggml*' -o -name 'ggml*.dll' 2>/dev/null | head -20 || true
    WHISPERCPP_OK=0
  else
    echo "Found ggml-cpu backend lib: $CPU_LIB"
  fi
  # (a3) each Linux module resolves libggml-base/libgomp on its own rpath, as a
  # plain dlopen (the Vulkan probe) needs. The Vulkan loader is the host driver's
  # and may be absent on a runner, so it is not counted.
  for lib in "$VK_LIB" "$CPU_LIB"; do
    case "$lib" in
      *.so*) ;;
      *) continue ;;
    esac
    MISSING=$(env -u LD_LIBRARY_PATH ldd "$lib" 2>/dev/null | grep '=> not found' | grep -v 'libvulkan\.so' || true)
    if [ -n "$MISSING" ]; then
      echo "::error::$lib does not resolve its bundled libs without LD_LIBRARY_PATH (collected outside the dir its rpath was set for):"
      echo "$MISSING"
      WHISPERCPP_OK=0
    else
      echo "Resolves without LD_LIBRARY_PATH: $lib"
    fi
  done
  # (b) frozen binary's Vulkan probe prints a single integer device count, exit 0.
  if PROBE_OUT=$(ANKI_MINER_ASR_VULKAN_PROBE=1 QT_QPA_PLATFORM=offscreen "$APP" 2>probe_err.log); then
    PROBE_OUT=$(printf '%s' "$PROBE_OUT" | tr -d '[:space:]')
    if printf '%s' "$PROBE_OUT" | grep -Eq '^[0-9]+$'; then
      echo "Vulkan device-count probe returned an integer: $PROBE_OUT (0 expected on GPU-less runners)"
    else
      echo "::error::Vulkan probe did not print a single integer device count: '$PROBE_OUT'"
      cat probe_err.log >&2 || true
      WHISPERCPP_OK=0
    fi
  else
    # The probe ALWAYS exits 0 by contract (its Python try/except prints "0" on any
    # error — an absent lib or a missing NEEDED dep raises OSError and is caught). The
    # ONE uncatchable case is a C++ abort: on a runner with the Vulkan loader but NO
    # ICD (no GPU driver — the norm for hosted CI), ggml-vulkan's get_device_count
    # calls vk::createInstance, which THROWS vk::IncompatibleDriverError ->
    # std::terminate -> SIGABRT, which ctypes/Python cannot catch, so the frozen
    # binary exits nonzero. That abort still PROVES loadability: the binary loaded
    # libggml-vulkan, resolved its symbols, and ran through libvulkan as far as
    # createInstance. The shipping app tolerates this identically — vulkan_device_count()
    # runs this probe as a subprocess and treats a nonzero exit as 0 devices (CPU
    # fallback). So an IncompatibleDriver abort is the GPU-less loadability-proven
    # outcome; any OTHER nonzero exit is a genuine load failure and still fails closed.
    if grep -qiE 'IncompatibleDriver|VK_ERROR_INCOMPATIBLE_DRIVER' probe_err.log; then
      echo "Vulkan probe aborted with IncompatibleDriver (loader present, no ICD on this GPU-less runner) — loadability proven, 0 devices"
    else
      echo "::error::Vulkan probe exited nonzero for a non-driver reason (frozen binary could not load the ASR/ggml chain)"
      cat probe_err.log >&2 || true
      WHISPERCPP_OK=0
    fi
  fi
  # (c) frozen binary imports pywhispercpp.model — the REAL runtime import chain
  # (pulls platformdirs/requests/tqdm) — AND, when a ggml acoustic model is
  # available via BUNDLE_SMOKE_GGML_MODEL, constructs a pywhispercpp Model +
  # runs a minimal CPU-backend decode. The construct+decode is what catches
  # DEFECT 1 (ggml_backend_load_all never called -> SIGABRT on first Model) and
  # DEFECT 2 (libggml-cpu not bundled -> no CPU fallback when no Vulkan device).
  # On a GPU-less runner the Model MUST fall back to the CPU backend and decode
  # without aborting; a SIGABRT (even IncompatibleDriver) is a FAIL here — unlike
  # the (b) probe, the decode has NO tolerated-abort case. With no model set the
  # decode is skipped (import/loadability only, as before) so CI stays green when
  # the release job ships no ggml model. The env array is empty (a safe no-op
  # prefix) when no model is provided.
  WHISPERCPP_MODEL_ENV=()
  if [ -n "${BUNDLE_SMOKE_GGML_MODEL:-}" ] && [ -f "${BUNDLE_SMOKE_GGML_MODEL}" ]; then
    echo "Using ggml model for construct+decode smoke: ${BUNDLE_SMOKE_GGML_MODEL}"
    WHISPERCPP_MODEL_ENV=(ANKI_MINER_SMOKE_GGML_MODEL="${BUNDLE_SMOKE_GGML_MODEL}")
  else
    echo "No BUNDLE_SMOKE_GGML_MODEL set — whispercpp smoke runs import-only (no decode)"
  fi
  if env "${WHISPERCPP_MODEL_ENV[@]}" ANKI_MINER_SMOKE=whispercpp QT_QPA_PLATFORM=offscreen "$APP" 2>&1 | tee smoke_whispercpp.log \
    && grep -q "BUNDLED_SMOKE_PASS" smoke_whispercpp.log; then
    echo "pywhispercpp.model resolved in the frozen bundle (import/construct/decode)"
  else
    echo "::error::pywhispercpp.model failed in the frozen bundle (import/construct/decode) — DEFECT 1/2 regressed or a transitive dep is missing (e.g. platformdirs, or find_spec.origin failed)"
    cat smoke_whispercpp.log >&2 || true
    WHISPERCPP_OK=0
  fi
  if [ "$WHISPERCPP_OK" = "1" ]; then
    echo "BUNDLED_WHISPERCPP_VULKAN_LOADABLE_PASS"
    echo "PASS whispercpp-vulkan"
  else
    echo "FAIL whispercpp-vulkan"
    FAILED+=("whispercpp-vulkan")
  fi
fi
echo

# --- 2c. libmpv smoke: bundled shared library present AND loadable -------------
# (a) file presence catches a vendor-fetch/spec-glob silent miss; (b) the frozen
# probe (ANKI_MINER_MPV_PROBE=1, routed in app.main before Qt init) dlopens the
# bundled libmpv through mpv_loader's resolution order and constructs a
# display-free core (vo=null/ao=null) — proving the library AND its dependency
# closure resolve inside the frozen tree (Linux loader path, macOS @loader_path,
# Windows add_dll_directory). Skippable per-leg via BUNDLE_SMOKE_SKIP_MPV=1.
echo "=== smoke: mpv (libmpv presence + frozen dlopen probe) ==="
if [ "${BUNDLE_SMOKE_SKIP_MPV:-}" = "1" ]; then
  echo "SKIP mpv (BUNDLE_SMOKE_SKIP_MPV=1)"
else
  LIBMPV=""
  for pat in 'libmpv-2.dll' 'mpv-2.dll' 'libmpv.so.2*' 'libmpv.2.dylib'; do
    LIBMPV=$(find "$DIST" -type f -name "$pat" | head -1)
    [ -n "$LIBMPV" ] && break
  done
  if [ -z "$LIBMPV" ]; then
    echo "::error::Bundled libmpv not found under $DIST — vendor fetch or spec glob missed"
    find "$DIST" -maxdepth 3 -name '*mpv*' || true
    FAILED+=("mpv")
  else
    mpv_ok=1
    # Windows: libmpv-2.dll has a LOAD-TIME import on vulkan-1.dll. windows-latest
    # resolves it from System32, so the frozen probe below passes even when it is
    # NOT bundled — the probe can't catch a dropped vulkan-1.dll. Assert it ships
    # in the tree so a bare machine (no Vulkan driver) can still load libmpv.
    case "$LIBMPV" in
      *-2.dll)
        if find "$DIST" -type f -name 'vulkan-1.dll' | grep -q .; then
          echo "Found bundled Vulkan loader (libmpv-2.dll load-time dep)"
        else
          echo "::error::vulkan-1.dll not bundled next to $LIBMPV — libmpv fails to load on machines without a Vulkan driver"
          mpv_ok=0
        fi
        ;;
    esac
    if ANKI_MINER_MPV_PROBE=1 QT_QPA_PLATFORM=offscreen "$APP" 2>&1 | tee smoke_mpv.log \
      && grep -q "MPV_PROBE_OK" smoke_mpv.log; then
      echo "Found bundled libmpv: $LIBMPV"
      # Informational: surface any host-only lib creep next to the bundled libmpv
      # (closure changes show up here in the log before they bite users).
      find "$DIST" -maxdepth 2 -name '*.so*' 2>/dev/null | grep -E 'asound|pulse|jack|pipewire|libGL|wayland' || true
    else
      mpv_ok=0
    fi
    if [ "$mpv_ok" = 1 ]; then
      echo "BUNDLED_MPV_PASS"
      echo "PASS mpv"
    else
      echo "FAIL mpv"
      FAILED+=("mpv")
    fi
  fi
fi
echo

# --- 2f. xcb: Qt's xcb platform plugin has its libxcb-* closure ----------------
# Qt >= 6.5's libqxcb.so hard-NEEDs a set of libxcb-* extensions. PyInstaller
# bundles the ones the build host has and only WARNS about the rest, and every
# leg above runs QT_QPA_PLATFORM=offscreen, so the xcb plugin never loads here.
# One missing aborts the app on any X11 host that lacks it ("no Qt platform
# plugin could be initialized") — v3.5.0 shipped that way. libxcb.so.1 itself is
# host-provided by design (PyInstaller excludes it); the "libxcb-" dash keeps it
# out of scope. File-only, no app run. No libqxcb.so (Windows/macOS) means SKIP.
echo "=== smoke: xcb (Qt xcb plugin's libxcb-* deps are bundled) ==="
QXCB=$(find "$DIST" -name 'libqxcb.so' -print -quit)
if [ -z "$QXCB" ]; then
  echo "SKIP xcb (no libqxcb.so in the bundle)"
elif ! QXCB_DYNAMIC=$(readelf -d "$QXCB" 2>&1); then
  echo "::error::readelf could not read $QXCB: $QXCB_DYNAMIC"
  echo "FAIL xcb"
  FAILED+=("xcb")
else
  XCB_MISSING=()
  for soname in $(printf '%s\n' "$QXCB_DYNAMIC" | sed -n 's/.*(NEEDED).*\[\(libxcb-[^]]*\)\].*/\1/p'); do
    [ -n "$(find "$DIST" -name "$soname" -print -quit)" ] || XCB_MISSING+=("$soname")
  done
  if [ ${#XCB_MISSING[@]} -gt 0 ]; then
    echo "::error::Qt's xcb plugin needs ${XCB_MISSING[*]}, not bundled — install them on the build runner (release.yml)"
    echo "FAIL xcb"
    FAILED+=("xcb")
  else
    echo "PASS xcb"
  fi
fi
echo

# --- 2d. language smokes: each mining language's tokenizer data survived -------
# OPT-IN, empty by default. BUNDLE_SMOKE_LANGS is a space-separated list of
# mining language codes; release.yml sets it to "zh ko". Empty means the loop runs
# zero times, which is what keeps the app-invocation count (and therefore
# tests/unit/test_bundle_smoke.py's len(homes) == 8: youtube, asr-absent,
# dictimport, cli, the CUDA probe, the Vulkan probe, whispercpp, mpv — the seeded
# asr and videoocr legs skip without a seed)
# unchanged for every caller that does not opt in.
if [ -n "${BUNDLE_SMOKE_LANGS:-}" ]; then
  read -r -a SMOKE_LANGS <<<"${BUNDLE_SMOKE_LANGS}"
  for lang in "${SMOKE_LANGS[@]}"; do
    echo "=== smoke: language $lang ==="
    # Every mining language's engine is an in-app download pack, not bundle
    # content (the bundle ships the tokenizer module alone), so each leg has to
    # be handed one. BUNDLE_SMOKE_PACK_SEEDS points at a directory holding one
    # <code>/ subdirectory per language; the release job fills it with
    # scripts/fetch_language_pack_seeds.py, which downloads and verifies exactly
    # what the app would. Same fail-open shape as the ggml conditional above: no
    # seed means the FETCH did not happen, which must skip the leg loudly rather
    # than red a release over a bundle that is correct.
    # RUNNER_TEMP is a backslash path on Windows (D:\a\_temp) and this loop runs
    # under bash on every OS. Normalise the separators: a backslash path that
    # does not resolve here would SKIP the leg with a warning rather than fail
    # it, i.e. lose the Windows language smokes silently.
    SEED_ROOT="${BUNDLE_SMOKE_PACK_SEEDS:-}"
    SEED_ROOT="${SEED_ROOT//\\//}"
    SEED="$SEED_ROOT/$lang"
    if [ -n "${BUNDLE_SMOKE_PACK_SEEDS:-}" ] && [ -d "$SEED" ]; then
      echo "Seeding the $lang language pack from $SEED"
      mkdir -p "$ANKI_MINER_HOME/language_packs"
      cp -R "$SEED" "$ANKI_MINER_HOME/language_packs/$lang"
      # Engine packs several languages share (languages.SHARED_PACK_CODES, "_"
      # prefixed) are seeded BESIDE the language by the seeder; a model pack's
      # `requires` only resolves when they are in the smoke home too.
      for shared in "$SEED_ROOT"/_*; do
        [ -d "$shared" ] || continue
        [ -e "$ANKI_MINER_HOME/language_packs/${shared##*/}" ] || cp -R "$shared" "$ANKI_MINER_HOME/language_packs/${shared##*/}"
      done
    else
      echo "::warning::no $lang seed under BUNDLE_SMOKE_PACK_SEEDS — the $lang language pack was not fetched, so the $lang leg cannot run"
      echo "SKIP language-$lang"
      echo
      continue
    fi
    if ANKI_MINER_SMOKE="$lang" QT_QPA_PLATFORM=offscreen "$APP" 2>&1 | tee "smoke_lang_$lang.log" \
      && grep -q "BUNDLED_SMOKE_PASS" "smoke_lang_$lang.log"; then
      echo "PASS language-$lang"
    else
      echo "FAIL language-$lang"
      FAILED+=("language-$lang")
    fi
    echo
  done
fi

# --- 3. ffmpeg encoder smoke: bundled ffmpeg ships the required encoders -------
# libwebp_anim is asserted separately because still-image libwebp builds would
# otherwise pass while animated-WebP screenshots fail at runtime.
# The required set is overridable via BUNDLE_SMOKE_FFMPEG_ENCODERS (space-
# separated). Default is the full set. Intel macOS drops libsvtav1: evermeet.cx
# x86_64 ffmpeg ships no SVT-AV1, and the app degrades gracefully (AVIF animated
# screenshots fall back / report unavailable; WebP animated + static still work).
REQUIRED_ENCODERS="${BUNDLE_SMOKE_FFMPEG_ENCODERS:-libmp3lame libopus libsvtav1 libwebp libwebp_anim}"
echo "=== smoke: ffmpeg encoders (required: $REQUIRED_ENCODERS) ==="
FF=""
for name in ffmpeg ffmpeg.exe; do
  FF=$(find "$DIST" -type f -name "$name" | head -1)
  [ -n "$FF" ] && break
done
if [ -z "$FF" ]; then
  echo "::error::Bundled ffmpeg not found under $DIST — spec did not bundle vendor/ffmpeg/"
  find "$DIST" -maxdepth 3 -name 'ffmpeg*' || true
  FAILED+=("ffmpeg-encoders")
else
  echo "Found bundled ffmpeg: $FF"
  chmod +x "$FF" 2>/dev/null || true
  ENC=$("$FF" -hide_banner -encoders 2>/dev/null || true)
  MISSING=""
  for e in $REQUIRED_ENCODERS; do
    echo "$ENC" | grep -q "$e" || MISSING="$MISSING $e"
  done
  if [ -n "$MISSING" ]; then
    echo "::error::Bundled ffmpeg is missing required encoder(s):$MISSING"
    FAILED+=("ffmpeg-encoders")
  else
    # ffprobe is the other half of the vendored pair and nothing else in CI
    # executes it. Since the shared build it has to find the libav*/libsw*
    # libraries through its own rpath, so run it here: a rewrite that reached
    # ffmpeg but missed ffprobe leaves the encoder check green and every probe
    # call site in the app broken.
    FP="$(dirname "$FF")/ffprobe"
    [ -f "$FP" ] || FP="$(dirname "$FF")/ffprobe.exe"
    chmod +x "$FP" 2>/dev/null || true
    if ! "$FP" -hide_banner -version >/dev/null 2>&1; then
      echo "::error::Bundled ffprobe did not run: $FP"
      FAILED+=("ffmpeg-encoders")
    else
      echo "BUNDLED_FFMPEG_ENCODERS_PASS: $REQUIRED_ENCODERS"
      echo "PASS ffmpeg-encoders"
    fi
  fi
fi
echo

# --- 4. condenser filter graph: bundled ffmpeg runs a real episode's graph ---
# The Audio Condenser keeps a file's dialogue with one atrim/asplit tree and a
# concat, a leaf per keep-period, and a 25-minute episode yields ~125-300 of
# them. The unit suite cannot see whether the VENDORED binary builds and runs a
# graph that size — that is a property of the shipped ffmpeg, so it is checked
# here, against the graph build_trim_concat_graph actually emits, over a source
# long enough that every period's piece flows through the concat.
#
# The graph is generated here in awk rather than imported from
# build_trim_concat_graph: this script runs against a BUILT bundle with only the
# shell's own tooling, and reaching for an interpreter made the smoke depend on
# whichever python happened to be on PATH. awk mirrors the same balanced tree;
# test_smoke_graph_matches_build_trim_concat_graph pins the two byte-for-byte.
#
# -/filter:a unconditionally, no probe: the bundle is pinned to ffmpeg 8 and the
# app picks this same spelling on it, so the smoke must exercise the spelling
# that actually ships. The old -filter_script:a was removed in ffmpeg 9.
GRAPH_TERMS="${BUNDLE_SMOKE_GRAPH_TERMS:-200}"
echo "=== smoke: condenser filter graph ($GRAPH_TERMS periods) ==="
if [ -z "$FF" ]; then
  echo "::warning::Skipping filter-graph smoke — no bundled ffmpeg (already reported above)"
else
  GRAPH_FILE="$SMOKE_HOME/condense_graph_smoke.txt"
  # Period i keeps [2i, 2i+1) seconds, as the Python test's (i*2000, i*2000+1000) ms.
  awk -v n="$GRAPH_TERMS" '
    function node(lo, hi, src,    mid) {      # balanced tree, same as the Python
      # Print each chain as it is built, never sprintf a subtree: mawk caps sprintf at 8 KB.
      printf "%s%satrim=start=%.3f:end=%.3f", sep, src, lo * 2, (hi - 1) * 2 + 1
      sep = ";"
      if (hi - lo == 1) {
        printf ",asetpts=N/SR/TB[t%d]", lo
        return
      }
      mid = lo + int((hi - lo) / 2)
      printf ",asplit=2[a%d_%d][b%d_%d]", lo, hi, lo, hi
      node(lo, mid, "[a" lo "_" hi "]")
      node(mid, hi, "[b" lo "_" hi "]")
    }
    BEGIN {
      sep = ""
      node(0, n, "")
      printf ";"
      for (i = 0; i < n; i++) printf "[t%d]", i
      printf "concat=n=%d:v=0:a=1", n
    }
  ' > "$GRAPH_FILE"
  if "$FF" -hide_banner -nostdin -v error \
      -f lavfi -i "anullsrc=r=44100:cl=stereo:d=$((GRAPH_TERMS * 2))" \
      -/filter:a "$GRAPH_FILE" -f null - 2>&1; then
    echo "BUNDLED_FFMPEG_GRAPH_PASS: $GRAPH_TERMS periods"
    echo "PASS condenser-filter-graph"
  else
    echo "::error::Bundled ffmpeg rejected a $GRAPH_TERMS-period condenser graph"
    echo "  (see build_trim_concat_graph)"
    FAILED+=("condenser-filter-graph")
  fi
fi
echo

# --- summary ------------------------------------------------------------------
if [ ${#FAILED[@]} -gt 0 ]; then
  echo "BUNDLE_SMOKE_FAILED: ${FAILED[*]}"
  exit 1
fi
echo "BUNDLE_SMOKE_ALL_PASS"
