"""Tests for file_pairing module."""

import logging
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest

from anki_miner.utils import file_pairing
from anki_miner.utils.file_pairing import (
    FilePair,
    FilePairMatcher,
    SubtitleLanguage,
    SubtitleTag,
    resolve_output_path,
    subtitle_language_tag,
)

# A name with a dakuten kana that genuinely decomposes under NFD. Common kana
# (ねこ, 東京, ファ) are byte-identical in NFC vs NFD and would NOT exercise the
# bug — guard that with an assertion in the fixture below.
_DECOMPOSING_STEM = "が01"
_NFC_NAME = unicodedata.normalize("NFC", _DECOMPOSING_STEM) + ".srt"
_NFD_NAME = unicodedata.normalize("NFD", _DECOMPOSING_STEM) + ".srt"


def test_decomposing_fixture_actually_diverges():
    """Self-check: the chosen name must differ in bytes between NFC and NFD,
    else every NFC/NFD test below is a false green."""
    assert _NFC_NAME.encode("utf-8") != _NFD_NAME.encode("utf-8")


class TestFilePair:
    """Tests for FilePair dataclass."""

    def test_stores_video_and_subtitle(self, tmp_path):
        """Should store provided video and subtitle paths."""
        video = tmp_path / "video.mp4"
        subtitle = tmp_path / "sub.ass"
        video.touch()
        subtitle.touch()

        pair = FilePair(video, subtitle)

        assert pair.video == video
        assert pair.subtitle == subtitle


class TestFilePairMatcher:
    """Tests for FilePairMatcher class."""

    class TestFindPairsByEpisodeNumber:
        """Tests for find_pairs_by_episode_number method."""

        def test_matches_by_episode_number(self, tmp_path):
            """Should match files with same episode number."""
            video_dir = tmp_path / "video"
            video_dir.mkdir()
            sub_dir = tmp_path / "subs"
            sub_dir.mkdir()

            # Different naming conventions, same episode
            (video_dir / "Anime_S01E01.mkv").touch()
            (sub_dir / "ep01.ass").touch()

            pairs = FilePairMatcher.find_pairs_by_episode_number(video_dir, sub_dir)

            assert len(pairs) == 1
            assert pairs[0].video.name == "Anime_S01E01.mkv"
            assert pairs[0].subtitle.name == "ep01.ass"

        def test_returns_filepair_objects(self, tmp_path):
            """Should return FilePair objects."""
            video_dir = tmp_path / "video"
            video_dir.mkdir()
            sub_dir = tmp_path / "subs"
            sub_dir.mkdir()

            (video_dir / "ep01.mp4").touch()
            (sub_dir / "ep01.ass").touch()

            pairs = FilePairMatcher.find_pairs_by_episode_number(video_dir, sub_dir)

            assert len(pairs) == 1
            assert isinstance(pairs[0], FilePair)

        def test_handles_different_padding(self, tmp_path):
            """Should match episodes with different zero-padding."""
            video_dir = tmp_path / "video"
            video_dir.mkdir()
            sub_dir = tmp_path / "subs"
            sub_dir.mkdir()

            (video_dir / "episode_1.mp4").touch()  # No padding
            (sub_dir / "sub_01.ass").touch()  # Zero-padded

            pairs = FilePairMatcher.find_pairs_by_episode_number(video_dir, sub_dir)

            assert len(pairs) == 1

        def test_default_subtitle_extensions_pair_vtt(self, tmp_path):
            """.vtt is in the mining default set, so a .vtt subtitle pairs with
            no caller-supplied extension set."""
            video_dir = tmp_path / "video"
            video_dir.mkdir()
            sub_dir = tmp_path / "subs"
            sub_dir.mkdir()

            (video_dir / "Show_01.mkv").touch()
            (sub_dir / "Show_01.vtt").touch()

            pairs = FilePairMatcher.find_pairs_by_episode_number(video_dir, sub_dir)

            assert len(pairs) == 1
            assert pairs[0].subtitle.name == "Show_01.vtt"

        def test_richer_format_outranks_vtt_by_default(self, tmp_path):
            """With both present the default priority prefers .srt over .vtt."""
            video_dir = tmp_path / "video"
            video_dir.mkdir()
            sub_dir = tmp_path / "subs"
            sub_dir.mkdir()

            (video_dir / "Show_01.mkv").touch()
            (sub_dir / "Show_01.vtt").touch()
            (sub_dir / "Show_01.srt").touch()

            pairs = FilePairMatcher.find_pairs_by_episode_number(video_dir, sub_dir)

            assert [pair.subtitle.name for pair in pairs] == ["Show_01.srt"]

        def test_default_subtitle_extensions_pair_smi(self, tmp_path):
            """SAMI (.smi), the long-standing Korean fansub format, pairs by default."""
            video_dir = tmp_path / "video"
            video_dir.mkdir()
            sub_dir = tmp_path / "subs"
            sub_dir.mkdir()

            (video_dir / "Show_01.mkv").touch()
            (sub_dir / "Show_01.smi").touch()

            pairs = FilePairMatcher.find_pairs_by_episode_number(video_dir, sub_dir)

            assert [pair.subtitle.name for pair in pairs] == ["Show_01.smi"]

        def test_every_other_format_outranks_smi(self, tmp_path):
            """SAMI sorts last: pysubs2 guesses nothing for the others' cue ends and keeps their styling."""
            video_dir = tmp_path / "video"
            video_dir.mkdir()
            sub_dir = tmp_path / "subs"
            sub_dir.mkdir()

            (video_dir / "Show_01.mkv").touch()
            (sub_dir / "Show_01.smi").touch()
            (sub_dir / "Show_01.vtt").touch()

            pairs = FilePairMatcher.find_pairs_by_episode_number(video_dir, sub_dir)

            assert [pair.subtitle.name for pair in pairs] == ["Show_01.vtt"]

        def test_custom_video_extensions_finds_audio(self, tmp_path):
            """Audio-only inputs pair when the caller supplies audio media
            extensions (condenser use case, D12)."""
            video_dir = tmp_path / "video"
            video_dir.mkdir()
            sub_dir = tmp_path / "subs"
            sub_dir.mkdir()

            (video_dir / "Show_01.m4b").touch()
            (sub_dir / "Show_01.srt").touch()

            # Default video set excludes .m4b → no pair.
            assert FilePairMatcher.find_pairs_by_episode_number(video_dir, sub_dir) == []

            pairs = FilePairMatcher.find_pairs_by_episode_number(
                video_dir, sub_dir, video_extensions=frozenset({".m4b"})
            )
            assert len(pairs) == 1
            assert pairs[0].video.name == "Show_01.m4b"

        def test_explicit_default_extensions_match_implicit(self, tmp_path):
            """Passing the class-default extension sets explicitly reproduces the
            None-default result exactly (byte-for-byte parity)."""
            video_dir = tmp_path / "video"
            video_dir.mkdir()
            sub_dir = tmp_path / "subs"
            sub_dir.mkdir()

            (video_dir / "Show_01.mkv").touch()
            (sub_dir / "Show_01.srt").touch()

            explicit = FilePairMatcher.find_pairs_by_episode_number(
                video_dir,
                sub_dir,
                video_extensions=FilePairMatcher.VIDEO_EXTENSIONS,
                subtitle_extensions=FilePairMatcher.SUBTITLE_EXTENSIONS,
            )
            implicit = FilePairMatcher.find_pairs_by_episode_number(video_dir, sub_dir)
            assert explicit == implicit
            assert len(implicit) == 1

        def test_pairs_sorted_by_episode_ascending(self, tmp_path):
            """The batch queue consumes this order, so it must be ascending by
            episode number regardless of filesystem iteration order (Issue #80)."""
            video_dir = tmp_path / "video"
            video_dir.mkdir()
            sub_dir = tmp_path / "subs"
            sub_dir.mkdir()

            # Created out of order; result must still be 01, 02, 03.
            for n in (3, 1, 2):
                (video_dir / f"Show_{n:02d}.mkv").touch()
                (sub_dir / f"Show_{n:02d}.srt").touch()

            pairs = FilePairMatcher.find_pairs_by_episode_number(video_dir, sub_dir)

            assert [p.video.name for p in pairs] == ["Show_01.mkv", "Show_02.mkv", "Show_03.mkv"]

        @pytest.mark.parametrize(
            ("subtitle_names", "subtitle_extensions", "expected"),
            [
                (("Show_01.srt", "Show_01.ssa", "Show_01.ass"), None, "Show_01.ass"),
                (("Show_01.srt", "Show_01.ssa"), None, "Show_01.ssa"),
                (("Show_01.vtt", "Show_01.srt"), frozenset({".vtt", ".srt"}), "Show_01.srt"),
                # A format in DEFAULT_SUBTITLE_PRIORITY outranks one that is not,
                # whatever the names: .vtt is ranked, .sub (MicroDVD) is not.
                (("Zulu_01.vtt", "Alpha_01.sub"), frozenset({".vtt", ".sub"}), "Zulu_01.vtt"),
                # Two equally unranked formats fall through to the name ordering.
                (("Zulu_01.sub", "Alpha_01.idx"), frozenset({".sub", ".idx"}), "Alpha_01.idx"),
                (("Zulu_01.vtt", "Alpha_01.vtt"), frozenset({".vtt"}), "Alpha_01.vtt"),
            ],
        )
        def test_subtitle_priority_is_independent_of_directory_order(
            self,
            tmp_path,
            monkeypatch,
            subtitle_names,
            subtitle_extensions,
            expected,
        ):
            video_dir = tmp_path / "video"
            video_dir.mkdir()
            sub_dir = tmp_path / "subs"
            sub_dir.mkdir()
            video = video_dir / "Show_01.mkv"
            video.touch()
            subtitles = [sub_dir / name for name in subtitle_names]
            for subtitle in subtitles:
                subtitle.touch()

            entries = {video_dir: [video], sub_dir: subtitles}
            monkeypatch.setattr(Path, "iterdir", lambda path: iter(entries[path]))

            pairs = FilePairMatcher.find_pairs_by_episode_number(
                video_dir,
                sub_dir,
                subtitle_extensions=subtitle_extensions,
            )

            assert [pair.subtitle.name for pair in pairs] == [expected]

        @pytest.mark.parametrize("reverse", [False, True])
        def test_video_pairing_is_independent_of_directory_order(self, tmp_path, monkeypatch, reverse):
            """Videos whose names collapse onto one episode number must pair
            deterministically: iterdir() enumeration order (filesystem-dependent)
            must never decide which subtitle a video receives."""
            video_dir = tmp_path / "video"
            video_dir.mkdir()
            sub_dir = tmp_path / "subs"
            sub_dir.mkdir()
            # Both stems end in the same bare number, so episode extraction
            # collapses them onto episode 1 and match order decides the pairing.
            videos = [video_dir / "Show Alpha 01.mkv", video_dir / "Show Beta 01.mkv"]
            subtitles = [sub_dir / "Show Alpha 01.srt", sub_dir / "Show Beta 01.srt"]
            for path in [*videos, *subtitles]:
                path.touch()
            ordered = list(reversed(videos)) if reverse else list(videos)

            entries = {video_dir: ordered, sub_dir: subtitles}
            monkeypatch.setattr(Path, "iterdir", lambda path: iter(entries[path]))

            pairs = FilePairMatcher.find_pairs_by_episode_number(video_dir, sub_dir)

            assert [(pair.video.name, pair.subtitle.name) for pair in pairs] == [
                ("Show Alpha 01.mkv", "Show Alpha 01.srt"),
                ("Show Beta 01.mkv", "Show Beta 01.srt"),
            ]

        @pytest.mark.parametrize("reverse", [False, True])
        def test_canonically_equivalent_names_pick_nfc_regardless_of_dir_order(self, tmp_path, monkeypatch, reverse):
            """NFC and NFD spellings share one _nfc key; the raw-name tie-break
            must make selection independent of iterdir() enumeration order."""
            video_dir = tmp_path / "video"
            video_dir.mkdir()
            sub_dir = tmp_path / "subs"
            sub_dir.mkdir()
            video = video_dir / (_DECOMPOSING_STEM + "_01.mkv")
            video.touch()
            names = [
                unicodedata.normalize("NFC", _DECOMPOSING_STEM) + "_01.srt",
                unicodedata.normalize("NFD", _DECOMPOSING_STEM) + "_01.srt",
            ]
            subtitles = [sub_dir / name for name in names]
            for subtitle in subtitles:
                subtitle.touch()
            ordered = list(reversed(subtitles)) if reverse else list(subtitles)

            entries = {video_dir: [video], sub_dir: ordered}
            monkeypatch.setattr(Path, "iterdir", lambda path: iter(entries[path]))

            pairs = FilePairMatcher.find_pairs_by_episode_number(video_dir, sub_dir)

            assert len(pairs) == 1
            # Raw-name key makes the winner order-independent. By codepoint
            # order the NFD spelling wins (base か U+304B < composed が U+304C).
            assert pairs[0].subtitle.name == names[1]


class TestResolveOutputPath:
    """Tests for resolve_output_path — the write-target resolver that stops the
    Windows duplicate-subtitle bug (visually-identical NFC/NFD or case variants)."""

    def test_no_match_returns_desired_path(self, tmp_path):
        """Empty dir → the exact requested path (create-new)."""
        assert resolve_output_path(tmp_path, _NFC_NAME) == tmp_path / _NFC_NAME

    def test_nonexistent_dir_returns_desired_path(self, tmp_path):
        """Unreadable / missing out_dir → desired path, no crash."""
        missing = tmp_path / "does" / "not" / "exist"
        assert resolve_output_path(missing, _NFC_NAME) == missing / _NFC_NAME

    def test_byte_exact_match_returned(self, tmp_path):
        """An existing byte-identical file is the target."""
        (tmp_path / _NFC_NAME).write_text("x")
        assert resolve_output_path(tmp_path, _NFC_NAME) == tmp_path / _NFC_NAME

    def test_nfd_on_disk_nfc_requested_returns_existing_nfd(self, tmp_path):
        """The bug: NFD file on disk + NFC request → resolve to the EXISTING
        NFD path so an overwrite replaces it in place (no twin)."""
        nfd = tmp_path / _NFD_NAME
        nfd.write_text("orig")
        resolved = resolve_output_path(tmp_path, _NFC_NAME)
        assert resolved == nfd
        # And it is the byte-distinct existing file, not a fresh NFC path.
        assert resolved.name.encode("utf-8") == _NFD_NAME.encode("utf-8")

    def test_byte_exact_wins_over_nfd_variant(self, tmp_path):
        """Both an NFC byte-exact and an NFD variant present → byte-exact wins."""
        (tmp_path / _NFD_NAME).write_text("nfd")
        (tmp_path / _NFC_NAME).write_text("nfc")
        assert resolve_output_path(tmp_path, _NFC_NAME) == tmp_path / _NFC_NAME

    def test_suffix_non_collision(self, tmp_path):
        """A same-stem different-extension file must NOT be matched: requesting
        .ass while .srt exists returns the .ass create-new path."""
        (tmp_path / (_DECOMPOSING_STEM + ".srt")).write_text("srt")
        want = _DECOMPOSING_STEM + ".ass"
        assert resolve_output_path(tmp_path, want) == tmp_path / want

    def test_ambiguous_multi_match_refuses_to_guess(self, tmp_path, monkeypatch):
        """≥2 distinct non-byte-exact normalized matches → return desired path
        (create exact bytes), never clobber an arbitrary unrelated file."""
        # Force case-insensitive matching so two case variants collide.
        monkeypatch.setattr(file_pairing, "_CASE_INSENSITIVE_FS", True)
        (tmp_path / "EP01.srt").write_text("a")
        (tmp_path / "eP01.srt").write_text("b")
        # Desired byte-exact ("ep01.srt") is absent; two normalized matches exist.
        assert resolve_output_path(tmp_path, "ep01.srt") == tmp_path / "ep01.srt"

    def test_case_sensitive_fs_does_not_clobber_case_variant(self, tmp_path, monkeypatch):
        """On a case-sensitive FS, a case-only difference is a DISTINCT file:
        requesting EP01.srt while ep01.srt exists must create EP01.srt, not
        overwrite the unrelated ep01.srt (data-loss guard)."""
        monkeypatch.setattr(file_pairing, "_CASE_INSENSITIVE_FS", False)
        (tmp_path / "ep01.srt").write_text("unrelated")
        assert resolve_output_path(tmp_path, "EP01.srt") == tmp_path / "EP01.srt"

    def test_darwin_keeps_requested_case_for_case_distinct_file(self, tmp_path):
        """Darwin may host a case-sensitive volume, so it must not enable
        explicit case folding for output paths."""
        (tmp_path / "ep01.srt").write_text("unrelated")
        code = (
            "import sys;"
            "from pathlib import Path;"
            "sys.platform='darwin';"
            "from anki_miner.utils.file_pairing import resolve_output_path;"
            "print(resolve_output_path(Path(sys.argv[1]), 'EP01.srt'))"
        )

        result = subprocess.run(
            [sys.executable, "-c", code, str(tmp_path)],
            check=True,
            capture_output=True,
            text=True,
        )

        assert result.stdout.strip() == str(tmp_path / "EP01.srt")

    def test_case_insensitive_fs_matches_case_variant(self, tmp_path, monkeypatch):
        """On a case-insensitive FS, a single case variant resolves to it."""
        monkeypatch.setattr(file_pairing, "_CASE_INSENSITIVE_FS", True)
        existing = tmp_path / "ep01.srt"
        existing.write_text("x")
        assert resolve_output_path(tmp_path, "EP01.srt") == existing


def test_find_sibling_subtitle_matches_nfd_stem(tmp_path):
    """find_sibling_subtitle (read path) now NFC-normalizes the stem, so a video
    with an NFC stem finds its NFD-encoded sibling subtitle."""
    from anki_miner.utils.file_pairing import find_sibling_subtitle

    video = tmp_path / (unicodedata.normalize("NFC", _DECOMPOSING_STEM) + ".mkv")
    video.touch()
    sub = tmp_path / _NFD_NAME
    sub.touch()
    assert find_sibling_subtitle(video) == sub


def test_find_sibling_subtitle_finds_a_smi(tmp_path):
    """Picking ep01.mkv on the video tab fills in the ep01.smi beside it."""
    from anki_miner.utils.file_pairing import find_sibling_subtitle

    (tmp_path / "ep01.mkv").touch()
    (tmp_path / "ep01.smi").touch()
    assert find_sibling_subtitle(tmp_path / "ep01.mkv") == tmp_path / "ep01.smi"


class TestFindSiblingSubtitleIdentity:
    def test_exact_stem_wins_over_earlier_casefold_match(self, monkeypatch):
        from anki_miner.utils.file_pairing import find_sibling_subtitle

        video = Path("/d/Ep.mkv")
        entries = [Path("/d/ep.ass"), Path("/d/Ep.ass")]
        monkeypatch.setattr(Path, "iterdir", lambda _path: iter(entries))
        monkeypatch.setattr(Path, "is_file", lambda _path: True)

        assert find_sibling_subtitle(video) == Path("/d/Ep.ass")

    def test_sole_casefold_match_is_returned(self, monkeypatch):
        from anki_miner.utils.file_pairing import find_sibling_subtitle

        video = Path("/d/Ep.mkv")
        entries = [Path("/d/ep.ass")]
        monkeypatch.setattr(Path, "iterdir", lambda _path: iter(entries))
        monkeypatch.setattr(Path, "is_file", lambda _path: True)

        assert find_sibling_subtitle(video) == Path("/d/ep.ass")

    def test_ambiguous_normalization_only_matches_return_none(self, monkeypatch):
        from anki_miner.utils.file_pairing import find_sibling_subtitle

        video = Path("/d/EP.mkv")
        entries = [Path("/d/ep.ass"), Path("/d/Ep.ass")]
        monkeypatch.setattr(Path, "iterdir", lambda _path: iter(entries))
        monkeypatch.setattr(Path, "is_file", lambda _path: True)

        assert find_sibling_subtitle(video) is None


class TestFindPairsMissingFolder:
    """A nonexistent or non-directory folder yields [] instead of aborting.

    Regression guard: an unhandled FileNotFoundError from iterdir() reaches a Qt
    slot and core-dumps the app (the trailing-space batch bug). The guard also
    covers a folder deleted between selection and processing (TOCTOU).
    """

    def test_nonexistent_video_folder_returns_empty(self, tmp_path):
        missing = tmp_path / "nope"  # never created
        subs = tmp_path / "subs"
        subs.mkdir()
        (subs / "ep01.srt").touch()
        assert FilePairMatcher.find_pairs_by_episode_number(missing, subs) == []

    def test_nonexistent_subtitle_folder_returns_empty(self, tmp_path):
        videos = tmp_path / "videos"
        videos.mkdir()
        (videos / "ep01.mkv").touch()
        missing = tmp_path / "nope"
        assert FilePairMatcher.find_pairs_by_episode_number(videos, missing) == []

    def test_both_missing_return_empty(self, tmp_path):
        assert FilePairMatcher.find_pairs_by_episode_number(tmp_path / "a", tmp_path / "b") == []

    def test_file_passed_as_folder_returns_empty(self, tmp_path):
        """A file path where a folder is expected (NotADirectoryError) also yields []."""
        a_file = tmp_path / "notafolder.txt"
        a_file.write_text("x")
        subs = tmp_path / "subs"
        subs.mkdir()
        assert FilePairMatcher.find_pairs_by_episode_number(a_file, subs) == []


class TestRetimedPreference:
    """Utilities → Retime writes ``<stem>_retimed.<ext>`` beside the original, so
    both files live in one folder. Discovery must reach for the retimed one —
    mining the off-timed original would silently undo the retime — while Retime
    itself opts out (``prefer_retimed=False``) so a rerun never retimes its own
    output.
    """

    @staticmethod
    def _folder(tmp_path: Path, *names: str) -> Path:
        for name in names:
            (tmp_path / name).touch()
        return tmp_path

    def test_retimed_subtitle_wins_the_pairing(self, tmp_path):
        folder = self._folder(tmp_path, "ep01.mkv", "ep01.srt", "ep01_retimed.srt")
        pairs = FilePairMatcher.find_pairs_by_episode_number(folder, folder)
        assert [p.subtitle.name for p in pairs] == ["ep01_retimed.srt"]

    def test_retimed_wins_over_a_higher_priority_extension(self, tmp_path):
        """A retimed .srt beats the .ass it was made from: format priority is
        the tiebreak between equals, not a reason to use the off-timed file."""
        folder = self._folder(tmp_path, "ep01.mkv", "ep01.ass", "ep01_retimed.srt")
        pairs = FilePairMatcher.find_pairs_by_episode_number(folder, folder)
        assert [p.subtitle.name for p in pairs] == ["ep01_retimed.srt"]

    def test_prefer_retimed_false_keeps_the_original(self, tmp_path):
        folder = self._folder(tmp_path, "ep01.mkv", "ep01.srt", "ep01_retimed.srt")
        pairs = FilePairMatcher.find_pairs_by_episode_number(folder, folder, prefer_retimed=False)
        assert [p.subtitle.name for p in pairs] == ["ep01.srt"]

    def test_no_retimed_file_changes_nothing(self, tmp_path):
        folder = self._folder(tmp_path, "ep01.mkv", "ep01.ass", "ep01.srt")
        pairs = FilePairMatcher.find_pairs_by_episode_number(folder, folder)
        assert [p.subtitle.name for p in pairs] == ["ep01.ass"]  # format priority still decides

    def test_sibling_lookup_prefers_the_retimed_file(self, tmp_path):
        from anki_miner.utils.file_pairing import find_sibling_subtitle

        self._folder(tmp_path, "ep01.mkv", "ep01.srt", "ep01_retimed.srt")
        assert find_sibling_subtitle(tmp_path / "ep01.mkv") == tmp_path / "ep01_retimed.srt"

    def test_sibling_lookup_prefers_retimed_across_extensions(self, tmp_path):
        from anki_miner.utils.file_pairing import find_sibling_subtitle

        self._folder(tmp_path, "ep01.mkv", "ep01.ass", "ep01_retimed.srt")
        assert find_sibling_subtitle(tmp_path / "ep01.mkv") == tmp_path / "ep01_retimed.srt"

    def test_sibling_lookup_falls_back_to_the_original(self, tmp_path):
        from anki_miner.utils.file_pairing import find_sibling_subtitle

        self._folder(tmp_path, "ep01.mkv", "ep01.srt")
        assert find_sibling_subtitle(tmp_path / "ep01.mkv") == tmp_path / "ep01.srt"

    def test_ambiguous_retimed_case_twins_return_none(self, monkeypatch):
        """Two retimed candidates matching only after casefolding are ambiguous;
        the read path refuses to let directory order decide (unchanged contract,
        now applied inside the retimed group too)."""
        from anki_miner.utils.file_pairing import find_sibling_subtitle

        video = Path("/d/EP01.mkv")
        entries = [Path("/d/ep01_retimed.ass"), Path("/d/Ep01_retimed.ass")]
        monkeypatch.setattr(Path, "iterdir", lambda _path: iter(entries))
        monkeypatch.setattr(Path, "is_file", lambda _path: True)

        assert find_sibling_subtitle(video) is None


class TestSecondaryFolderPairing:
    """A third folder pairs by the same episode-number rule (batch F7)."""

    @staticmethod
    def _make(folder: Path, *names: str) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        for name in names:
            (folder / name).touch()

    def test_no_secondary_folder_leaves_the_field_none(self, tmp_path):
        self._make(tmp_path / "v", "EP01.mkv")
        self._make(tmp_path / "s", "EP01.ass")
        pairs = FilePairMatcher.find_pairs_by_episode_number(tmp_path / "v", tmp_path / "s")
        assert [p.secondary for p in pairs] == [None]

    def test_secondary_matches_by_episode_number_across_naming(self, tmp_path):
        self._make(tmp_path / "v", "Show_01.mkv", "Show_02.mkv")
        self._make(tmp_path / "s", "sub_ep01.ass", "sub_ep02.ass")
        self._make(tmp_path / "t", "S01E01.en.srt", "S01E02.en.srt")
        pairs = FilePairMatcher.find_pairs_by_episode_number(
            tmp_path / "v", tmp_path / "s", secondary_folder=tmp_path / "t"
        )
        assert [p.secondary.name for p in pairs] == ["S01E01.en.srt", "S01E02.en.srt"]

    def test_an_episode_with_no_translation_pairs_with_none(self, tmp_path):
        self._make(tmp_path / "v", "EP01.mkv", "EP02.mkv")
        self._make(tmp_path / "s", "EP01.ass", "EP02.ass")
        self._make(tmp_path / "t", "EP01.en.srt")
        pairs = FilePairMatcher.find_pairs_by_episode_number(
            tmp_path / "v", tmp_path / "s", secondary_folder=tmp_path / "t"
        )
        assert [(p.video.stem, p.secondary.name if p.secondary else None) for p in pairs] == [
            ("EP01", "EP01.en.srt"),
            ("EP02", None),
        ]

    def test_an_unreadable_secondary_folder_degrades_to_no_translations(self, tmp_path):
        self._make(tmp_path / "v", "EP01.mkv")
        self._make(tmp_path / "s", "EP01.ass")
        pairs = FilePairMatcher.find_pairs_by_episode_number(
            tmp_path / "v", tmp_path / "s", secondary_folder=tmp_path / "gone"
        )
        assert len(pairs) == 1
        assert pairs[0].secondary is None

    def test_an_unreadable_secondary_folder_logs_exactly_once(self, tmp_path, caplog):
        self._make(tmp_path / "v", "EP01.mkv")
        self._make(tmp_path / "s", "EP01.ass")
        with caplog.at_level(logging.INFO, logger="anki_miner.utils.file_pairing"):
            FilePairMatcher.find_pairs_by_episode_number(
                tmp_path / "v", tmp_path / "s", secondary_folder=tmp_path / "gone"
            )
        warned = [
            r for r in caplog.records if r.name == "anki_miner.utils.file_pairing" and r.levelno >= logging.WARNING
        ]
        assert len(warned) == 1
        assert "translation subtitles" in warned[0].getMessage()
        assert not any(r.getMessage().startswith("secondary subtitles") for r in caplog.records)

    def test_an_empty_secondary_folder_still_logs_its_one_info_line(self, tmp_path, caplog):
        """The guard must only silence the line after a FAILED scan; a readable,
        empty folder keeps its existing INFO line (unchanged behaviour)."""
        self._make(tmp_path / "v", "EP01.mkv")
        self._make(tmp_path / "s", "EP01.ass")
        (tmp_path / "t").mkdir()
        with caplog.at_level(logging.INFO, logger="anki_miner.utils.file_pairing"):
            pairs = FilePairMatcher.find_pairs_by_episode_number(
                tmp_path / "v", tmp_path / "s", secondary_folder=tmp_path / "t"
            )
        assert pairs[0].secondary is None
        secondary = [r for r in caplog.records if r.getMessage().startswith("secondary subtitles")]
        assert [r.levelno for r in secondary] == [logging.INFO]

    def test_the_same_folder_twice_attaches_nothing(self, tmp_path):
        """Pointing the translation folder at the mining folder would make every
        card's translation its own sentence. Refused once, here, rather than in
        each of the four callers."""
        self._make(tmp_path / "v", "EP01.mkv")
        self._make(tmp_path / "s", "EP01.ass")
        pairs = FilePairMatcher.find_pairs_by_episode_number(
            tmp_path / "v", tmp_path / "s", secondary_folder=tmp_path / "s"
        )
        assert pairs[0].secondary is None

    def test_secondary_pairing_does_not_disturb_the_primary(self, tmp_path):
        self._make(tmp_path / "v", "EP01.mkv")
        self._make(tmp_path / "s", "EP01.srt", "EP01.ass")
        self._make(tmp_path / "t", "EP01.en.srt")
        pairs = FilePairMatcher.find_pairs_by_episode_number(
            tmp_path / "v", tmp_path / "s", secondary_folder=tmp_path / "t"
        )
        assert pairs[0].subtitle.name == "EP01.ass"  # format priority still decides

    def test_the_translation_track_also_prefers_a_retimed_file(self, tmp_path):
        self._make(tmp_path / "v", "EP01.mkv")
        self._make(tmp_path / "s", "EP01.ass")
        self._make(tmp_path / "t", "EP01.srt", "EP01_retimed.srt")
        pairs = FilePairMatcher.find_pairs_by_episode_number(
            tmp_path / "v", tmp_path / "s", secondary_folder=tmp_path / "t"
        )
        assert pairs[0].secondary.name == "EP01_retimed.srt"


#: Start of a real AppleDouble header (magic, version, "Mac OS X" filler, two
#: entries, the first 0xEB0 bytes long). Decoding it as UTF-8 fails on the 0xB0
#: at offset 37 — the exact error a paired sidecar raised in the parser.
_APPLEDOUBLE_HEADER = (
    b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X        \x00\x02\x00\x00\x00\x09\x00\x00\x00\x32\x00\x00\x0e\xb0"
)


class TestAppleDoubleSidecars:
    """macOS writes a ``._<name>`` sidecar beside every file on a non-HFS volume.

    The sidecar keeps the real file's extension, and ``.`` sorts before any
    letter, so it used to win the episode number and the real subtitle was
    skipped as a collision.
    """

    @staticmethod
    def _make(folder: Path, *names: str) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        for name in names:
            (folder / f"._{name}").write_bytes(_APPLEDOUBLE_HEADER)
            (folder / name).touch()

    def test_a_subtitle_sidecar_does_not_take_the_episode(self, tmp_path):
        (tmp_path / "v").mkdir()
        (tmp_path / "v" / "Show.S02E08.mkv").touch()
        self._make(tmp_path / "s", "Show.S02E08.ko.srt")
        pairs = FilePairMatcher.find_pairs_by_episode_number(tmp_path / "v", tmp_path / "s")
        assert [(p.video.name, p.subtitle.name) for p in pairs] == [("Show.S02E08.mkv", "Show.S02E08.ko.srt")]

    def test_sidecars_on_both_sides_pair_nothing_extra(self, tmp_path):
        self._make(tmp_path / "v", "Show.S02E07.mkv", "Show.S02E08.mkv")
        self._make(tmp_path / "s", "Show.S02E07.ko.srt", "Show.S02E08.ko.srt")
        pairs = FilePairMatcher.find_pairs_by_episode_number(tmp_path / "v", tmp_path / "s")
        assert [(p.video.name, p.subtitle.name) for p in pairs] == [
            ("Show.S02E07.mkv", "Show.S02E07.ko.srt"),
            ("Show.S02E08.mkv", "Show.S02E08.ko.srt"),
        ]

    def test_a_translation_sidecar_does_not_take_the_episode(self, tmp_path):
        (tmp_path / "v").mkdir()
        (tmp_path / "v" / "EP01.mkv").touch()
        (tmp_path / "s").mkdir()
        (tmp_path / "s" / "EP01.ass").touch()
        self._make(tmp_path / "t", "EP01.en.srt")
        pairs = FilePairMatcher.find_pairs_by_episode_number(
            tmp_path / "v", tmp_path / "s", secondary_folder=tmp_path / "t"
        )
        assert [p.secondary.name for p in pairs] == ["EP01.en.srt"]


#: Japanese mining, read against a small universe that includes the
#: two-letter codes most likely to collide with title words ("in", "it", "no").
JA = SubtitleLanguage(
    mining=frozenset({"ja", "jpn", "japanese", "jp"}),
    known=frozenset(
        {"ja", "jpn", "japanese", "jp", "en", "eng", "english", "in", "id", "ind", "indonesian", "es", "spa", "pt"}
        | {"no", "nor", "norwegian", "it", "ita", "italian"}
    ),
)


@pytest.mark.parametrize(
    ("name", "tag"),
    [
        ("ep01.ja.srt", SubtitleTag.MINING),
        ("ep01.jpn.ass", SubtitleTag.MINING),
        ("ep01.ja-JP.srt", SubtitleTag.MINING),
        ("ep01.ja_retimed.srt", SubtitleTag.MINING),  # Retime output of ep01.ja.srt
        ("Show.S01E01.WEBRip.Netflix.ja[cc].srt", SubtitleTag.MINING),  # Kitsunekko naming
        ("ja.srt", SubtitleTag.MINING),  # a name made only of tags reads in any case
        ("3_Japanese.srt", SubtitleTag.MINING),  # Subs/<episode>/ rip layout
        ("ep01.en.srt", SubtitleTag.OTHER),
        ("ep01.en.forced.srt", SubtitleTag.OTHER),
        ("Title [abc123].en-US.vtt", SubtitleTag.OTHER),  # yt-dlp
        ("ep01.pt-BR.srt", SubtitleTag.OTHER),
        ("English.srt", SubtitleTag.OTHER),
        ("2_English.srt", SubtitleTag.OTHER),
        ("ep01.srt", SubtitleTag.UNTAGGED),
        ("Show.All.In.srt", SubtitleTag.UNTAGGED),  # capitalised title words are not tags
        ("Show - 01.srt", SubtitleTag.UNTAGGED),
        ("No. 6 - 01.srt", SubtitleTag.UNTAGGED),  # "No" is a title, not Norwegian
        ("It.2017.srt", SubtitleTag.UNTAGGED),  # "It" is a title, not Italian
        ("Movie.2019.English.srt", SubtitleTag.OTHER),  # a spelled-out name in the last part counts
        ("movie.2019.english.srt", SubtitleTag.OTHER),
        ("my.big.fat.italian.wedding.srt", SubtitleTag.UNTAGGED),  # a name counts only last, whatever its case
        ("the.english.patient.srt", SubtitleTag.UNTAGGED),
    ],
)
def test_subtitle_language_tag(name, tag):
    assert subtitle_language_tag(Path(name), JA) is tag


def test_subtitle_language_tag_without_language_is_untagged():
    assert subtitle_language_tag(Path("ep01.en.srt"), None) is SubtitleTag.UNTAGGED


@pytest.mark.parametrize(
    ("name", "tag"),
    [
        ("Show - 01.ENG.srt", SubtitleTag.OTHER),  # all-caps three-letter code
        ("Show - 01.JPN.srt", SubtitleTag.MINING),
        ("Movie.en.sdh.forced.srt", SubtitleTag.OTHER),  # Plex: flags after the tag
        ("Show - 01.en.default.forced.srt", SubtitleTag.OTHER),  # Jellyfin
        ("Movie.English (SDH).srt", SubtitleTag.OTHER),
        ("EP01_track4_[eng].ass", SubtitleTag.OTHER),  # mkvextract / gMKVExtractGUI
        ("Show - 01 [jpn].srt", SubtitleTag.MINING),
    ],
)
def test_subtitle_language_tag_reads_tool_and_library_names(name, tag):
    """Final review, Important 1: these read as untagged, so another language was auto-filled."""
    assert subtitle_language_tag(Path(name), JA) is tag


class TestBatchLanguageRanking:
    """Two subtitles for one episode: the mining language's wins, nothing is dropped."""

    @staticmethod
    def _subtitles_for(tmp_path: Path, *names: str, language=JA) -> list[str]:
        for name in ("Show - 01.mkv", *names):
            (tmp_path / name).touch()
        pairs = FilePairMatcher.find_pairs_by_episode_number(tmp_path, tmp_path, language=language)
        return [p.subtitle.name for p in pairs]

    def test_mining_language_tag_wins_the_episode(self, tmp_path):
        assert self._subtitles_for(tmp_path, "Show - 01.en.srt", "Show - 01.ja.srt") == ["Show - 01.ja.srt"]

    def test_mining_tag_beats_a_richer_untagged_format(self, tmp_path):
        assert self._subtitles_for(tmp_path, "Show - 01.ass", "Show - 01.ja.srt") == ["Show - 01.ja.srt"]

    def test_other_language_alone_still_pairs(self, tmp_path):
        """Ranking only: an episode whose one subtitle is English still counts."""
        assert self._subtitles_for(tmp_path, "Show - 01.en.srt") == ["Show - 01.en.srt"]

    def test_full_track_beats_forced(self, tmp_path):
        names = ("Show - 01.ja.forced.srt", "Show - 01.ja.srt")
        assert self._subtitles_for(tmp_path, *names) == ["Show - 01.ja.srt"]

    def test_forced_loses_without_a_language_too(self, tmp_path):
        names = ("Show - 01.ja.forced.srt", "Show - 01.ja.srt")
        assert self._subtitles_for(tmp_path, *names, language=None) == ["Show - 01.ja.srt"]

    def test_retime_of_the_mining_track_still_wins(self, tmp_path):
        names = ("Show - 01.ja.ass", "Show - 01.ja_retimed.srt", "Show - 01.en.srt")
        assert self._subtitles_for(tmp_path, *names) == ["Show - 01.ja_retimed.srt"]

    def test_retime_of_another_language_loses_to_the_mining_track(self, tmp_path):
        names = ("Show - 01.en_retimed.srt", "Show - 01.ja.ass")
        assert self._subtitles_for(tmp_path, *names) == ["Show - 01.ja.ass"]

    def test_uppercase_codes_rank_too(self, tmp_path):
        assert self._subtitles_for(tmp_path, "Show - 01.ENG.srt", "Show - 01.JPN.srt") == ["Show - 01.JPN.srt"]

    def test_other_language_loses_even_when_only_it_names_the_season(self, tmp_path):
        """The season preference re-ordered the ranked list, so the release's English file won."""
        (tmp_path / "Show.S01E05.mkv").touch()
        for names in (
            ("Show.S01E05.en.srt", "Show - 05.ja.srt"),
            ("Show.S01E05.en.srt", "Show - 05.srt"),
            ("Show.S01E05.srt", "Show - 05.ja.srt"),
        ):
            folder = tmp_path / names[0] / names[1]
            folder.mkdir(parents=True)
            for name in names:
                (folder / name).touch()
            pairs = FilePairMatcher.find_pairs_by_episode_number(tmp_path, folder, language=JA)
            assert [p.subtitle.name for p in pairs] == [names[1]]


@pytest.mark.parametrize(
    ("name", "tag"),
    [
        ("Show 01_ja.srt", SubtitleTag.MINING),
        ("EP01_en.srt", SubtitleTag.OTHER),
        ("EP01-en.srt", SubtitleTag.OTHER),
        ("EP01-pt-BR.srt", SubtitleTag.OTHER),
        ("EP01_English.srt", SubtitleTag.OTHER),
        ("Show.S01E01_ja.srt", SubtitleTag.MINING),
        ("EP01_en.forced.srt", SubtitleTag.OTHER),
        ("EP01_ja_retimed.srt", SubtitleTag.MINING),
        ("Kaguya_no.srt", SubtitleTag.UNTAGGED),  # no episode number before it: a title word
        ("Show 01-It.srt", SubtitleTag.UNTAGGED),
        ("Show 01_cc.srt", SubtitleTag.UNTAGGED),
        ("Show.S01E01.1080p.x264-ITA.srt", SubtitleTag.UNTAGGED),  # a release group, not Italian
    ],
)
def test_subtitle_language_tag_reads_a_code_joined_to_the_episode_number(name, tag):
    assert subtitle_language_tag(Path(name), JA) is tag
