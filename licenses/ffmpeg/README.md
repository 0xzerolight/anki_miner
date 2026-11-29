# Bundled FFmpeg — license and source offer

Anki Miner's downloadable binaries (Linux AppImage and `.deb`, Windows
installer, macOS bundle) ship with a GPL build of
[FFmpeg](https://ffmpeg.org). These builds
are licensed under the **GNU General Public License, version 3** — the full text
is in [`COPYING.GPLv3`](COPYING.GPLv3).

## What is bundled, and what is not

| Distribution | Bundles FFmpeg? |
|--------------|-----------------|
| Linux AppImage | yes |
| Windows installer | yes |
| macOS bundle | yes |
| `.deb` package | yes |
| `pip` / `pipx` install | no — uses ffmpeg from the system / PATH |

The `pip` and `pipx` installs do not contain FFmpeg, so the GPL source offer
below does not apply to them.

## Upstream build sources

The bundled binaries are pre-built builds taken from:

- **Linux & Windows** — [BtbN/FFmpeg-Builds](https://github.com/BtbN/FFmpeg-Builds),
  release tag `autobuild-2026-05-31-13-22`, FFmpeg version
  `n8.1.1-9-g58d4114d36` (the `gpl-shared-8.1` variant: `ffmpeg` and `ffprobe`
  over shared `libav*`/`libsw*` libraries, all of which are bundled).
- **macOS (arm64)** — static FFmpeg 8.1 arm64 build originally from
  [osxexperts.net](https://www.osxexperts.net), now served byte-identical from
  the `vendor-ffmpeg-macos-arm64-20261129` release of
  [0xzerolight/anki_miner_assets](https://github.com/0xzerolight/anki_miner_assets/releases)
  (its `SOURCES.txt` records the configuration).
- **macOS (Intel / x86_64)** — [evermeet.cx](https://evermeet.cx/ffmpeg/) static
  FFmpeg 8.1.2 Intel build.

## Written offer of source

The complete corresponding source for these FFmpeg versions is the FFmpeg
project's own source. It is available from the FFmpeg project at
<https://ffmpeg.org>, its release archives at <https://ffmpeg.org/releases/>,
and its git repository at <https://github.com/FFmpeg/FFmpeg>, as well as from
the build providers listed above.

On request we will provide, or point you to, the exact corresponding source for
the bundled version. Open an issue at
<https://github.com/0xzerolight/anki_miner/issues> and reference the FFmpeg
version string shown above.
