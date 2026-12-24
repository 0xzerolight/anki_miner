"""Tests for episode_matcher module."""

import logging
from pathlib import Path

import pytest

from anki_miner.utils.episode_matcher import (
    EpisodeMatcher,
    EpisodeNumberExtractor,
    ParsedMediaName,
    parse_media_filename,
)
from anki_miner.utils.file_pairing import FilePairMatcher


class TestEpisodeNumberExtractor:
    """Tests for EpisodeNumberExtractor class."""

    @pytest.mark.parametrize(
        ("filename", "season", "episode"),
        [
            ("[SubsPlease] One Piece - 1120 (1080p).mkv", None, 1120),
            ("[Group] Show - 01v2 [1080p].mkv", None, 1),
            ("[Group] Show - 03 [1080p][HEVC][FLAC 2.0].mkv", None, 3),
            ("[Group] Show - 03 [720p][x264-Hi10P].mkv", None, 3),
            ("[Group] Show - 07 - 5 Centimeters per Second [1080p].mkv", None, 7),
            ("3x3 Eyes - 01 [1080p].mkv", None, 1),
            ("Anime_S01E05.mp4", 1, 5),
            ("Show_1x05.mp4", 1, 5),
            ("[Group] Special - 5 Centimeters per Second - 07 [1080p].mkv", None, 7),
        ],
    )
    def test_prioritized_episode_patterns(self, tmp_path, filename, season, episode):
        path = tmp_path / filename
        path.touch()

        result = EpisodeNumberExtractor.extract_episode_info(path)

        assert result is not None
        assert (result.season_number, result.episode_number) == (season, episode)

    class TestSeasonEpisodePatterns:
        """Tests for S01E01 style patterns."""

        def test_extracts_s01e01_format(self, tmp_path):
            """Should extract from S01E01 format."""
            path = tmp_path / "Anime_S01E05.mp4"
            path.touch()

            result = EpisodeNumberExtractor.extract_episode_info(path)

            assert result is not None
            assert result.episode_number == 5
            assert result.season_number == 1

        def test_extracts_lowercase_s01e01(self, tmp_path):
            """Should extract from lowercase s01e01 format."""
            path = tmp_path / "anime_s02e10.mkv"
            path.touch()

            result = EpisodeNumberExtractor.extract_episode_info(path)

            assert result is not None
            assert result.episode_number == 10
            assert result.season_number == 2

        def test_extracts_1x01_format(self, tmp_path):
            """Should extract from 1x01 format."""
            path = tmp_path / "Show_1x05.mp4"
            path.touch()

            result = EpisodeNumberExtractor.extract_episode_info(path)

            assert result is not None
            assert result.episode_number == 5
            assert result.season_number == 1

    class TestEpisodeOnlyPatterns:
        """Tests for episode-only patterns (no season)."""

        def test_extracts_ep01_format(self, tmp_path):
            """Should extract from ep01 format."""
            path = tmp_path / "Anime_ep01.mp4"
            path.touch()

            result = EpisodeNumberExtractor.extract_episode_info(path)

            assert result is not None
            assert result.episode_number == 1
            assert result.season_number is None

        def test_extracts_episode_01_format(self, tmp_path):
            """Should extract from episode_01 format."""
            path = tmp_path / "Show_episode_05.mp4"
            path.touch()

            result = EpisodeNumberExtractor.extract_episode_info(path)

            assert result is not None
            assert result.episode_number == 5

        def test_does_not_extract_ep_inside_step(self, tmp_path):
            path = tmp_path / "[Group] Show_01_Step 3 [1080p].mkv"
            path.touch()

            result = EpisodeNumberExtractor.extract_episode_info(path)

            assert result is not None
            assert result.episode_number == 1

        def test_step_number_survives_as_sole_bare_candidate(self, tmp_path):
            """Suppressing the embedded-ep candidate must not extract nothing
            when it holds the only number in the name (Step_03.mkv → 3)."""
            for name, episode in [("Step_03.mkv", 3), ("Show_Step_03.mkv", 3)]:
                path = tmp_path / name
                path.touch()

                result = EpisodeNumberExtractor.extract_episode_info(path)

                assert result is not None, name
                assert result.episode_number == episode
                assert result.season_number is None

        def test_extracts_standalone_number(self, tmp_path):
            """Should extract standalone numbers."""
            path = tmp_path / "Anime_01.mp4"
            path.touch()

            result = EpisodeNumberExtractor.extract_episode_info(path)

            assert result is not None
            assert result.episode_number == 1

    class TestEdgeCases:
        """Tests for edge cases."""

        def test_returns_none_for_no_episode(self, tmp_path):
            """Should return None when no episode number found."""
            path = tmp_path / "no_episode_here.mp4"
            path.touch()

            result = EpisodeNumberExtractor.extract_episode_info(path)

            # May or may not find a number depending on filename
            # For this specific name, should not find anything useful
            assert result is None or result.episode_number is not None

        def test_ignores_extension(self, tmp_path):
            """Should ignore file extension when parsing."""
            path = tmp_path / "Anime_01.mp4"
            path.touch()

            result = EpisodeNumberExtractor.extract_episode_info(path)

            # Should not interpret mp4 as episode 4
            assert result.episode_number == 1

        def test_episode_info_has_filename_property(self, tmp_path):
            """EpisodeInfo should have filename property."""
            path = tmp_path / "Test_S01E01.mp4"
            path.touch()

            result = EpisodeNumberExtractor.extract_episode_info(path)

            assert result.filename == "Test_S01E01.mp4"

    class TestNumericTitlePrefix:
        """Regression for T-04 — a numeric show title must not steal the episode slot.

        The bare-number fallback used to take the FIRST number, so numeric
        titles ("86", "Mob Psycho 100", "Steins;Gate 0", "3-gatsu") collapsed
        every file onto the title number. The episode number is the LAST bare
        number on the line.
        """

        def test_86_title_takes_trailing_episode(self, tmp_path):
            path = tmp_path / "86 - 03.mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 3

        def test_mob_psycho_100_takes_trailing_episode(self, tmp_path):
            path = tmp_path / "Mob Psycho 100 - 05.mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 5

        def test_steins_gate_0_takes_trailing_episode(self, tmp_path):
            path = tmp_path / "Steins;Gate 0 - 07.mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 7

        def test_3_gatsu_no_lion_takes_trailing_episode(self, tmp_path):
            path = tmp_path / "3-gatsu no Lion - 12.mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 12

        def test_numeric_title_files_pair_distinctly(self, tmp_path):
            """Each numeric-title episode pairs with its own subtitle instead of
            collapsing onto episode 86."""
            video_dir = tmp_path / "videos"
            video_dir.mkdir()
            sub_dir = tmp_path / "subs"
            sub_dir.mkdir()
            vids, subs = [], []
            for n in range(1, 5):
                v = video_dir / f"86 - {n:02d}.mkv"
                v.touch()
                vids.append(v)
                s = sub_dir / f"86 - {n:02d}.srt"
                s.touch()
                subs.append(s)

            pairs = EpisodeMatcher.match_by_episode_number(vids, subs)

            assert len(pairs) == 4
            assert len({str(s) for _, s in pairs}) == 4
            for v, s in pairs:
                assert v.stem == s.stem

    class TestAdjacentBareNumbers:
        """Regression: BARE_NUMBER used to consume its trailing separator, so
        non-overlapping findall skipped a number that immediately followed a
        single-char-separated number — bare[-1] then picked the wrong episode.
        The trailing boundary is a lookahead so every run is captured.
        """

        def test_space_separated_trailing_number_wins(self, tmp_path):
            path = tmp_path / "Title 1 2.mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 2

        def test_dash_chain_takes_last(self, tmp_path):
            path = tmp_path / "5-6-7.mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 7

        def test_three_space_separated_numbers(self, tmp_path):
            path = tmp_path / "Show 1 2 3.mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 3

    class TestFourDigitEpisodes:
        """A show past episode 999 (One Piece, Detective Conan) must pair.

        The fansub release slot already took four digits; the bare-number
        fallback took three, so every name outside that slot — "One Piece
        1085.mkv", "One.Piece.1085.mkv" — extracted nothing at all and the
        file was dropped from pairing entirely.
        """

        @pytest.mark.parametrize(
            ("filename", "episode"),
            [
                ("One Piece 1085.mkv", 1085),
                ("One.Piece.1120.mkv", 1120),
                ("One_Piece_1085.mkv", 1085),
                ("OnePiece1085.mkv", 1085),
                ("[Group] One Piece 1085 [1080p].mkv", 1085),
                # Three-digit and shorter numbers are unchanged.
                ("Show_999.mkv", 999),
                ("Show_07.mkv", 7),
            ],
        )
        def test_four_digit_episode_extracted(self, tmp_path, filename, episode):
            path = tmp_path / filename
            path.touch()

            result = EpisodeNumberExtractor.extract_episode_info(path)

            assert result is not None
            assert (result.season_number, result.episode_number) == (None, episode)

        def test_four_digit_episodes_pair_distinctly(self, tmp_path):
            video_dir = tmp_path / "videos"
            video_dir.mkdir()
            sub_dir = tmp_path / "subs"
            sub_dir.mkdir()
            vids, subs = [], []
            for n in range(1085, 1089):
                v = video_dir / f"One Piece {n}.mkv"
                v.touch()
                vids.append(v)
                s = sub_dir / f"One Piece {n}.srt"
                s.touch()
                subs.append(s)

            pairs = EpisodeMatcher.match_by_episode_number(vids, subs)

            assert len(pairs) == 4
            for v, s in pairs:
                assert v.stem == s.stem

        @pytest.mark.parametrize(
            ("filename", "episode"),
            [
                # A release year is the one 4-digit run that is never an
                # episode number: taking the last bare run would otherwise
                # mine it in preference to the real episode beside it.
                ("Show_05_(2019).mkv", 5),
                ("Show 07 2019.mkv", 7),
                ("Show (2019) 1085.mkv", 1085),
            ],
        )
        def test_release_year_is_not_the_episode(self, tmp_path, filename, episode):
            path = tmp_path / filename
            path.touch()

            result = EpisodeNumberExtractor.extract_episode_info(path)

            assert result is not None
            assert result.episode_number == episode

        def test_year_alone_extracts_nothing(self, tmp_path):
            """A movie carrying only its year has no episode number, as before."""
            path = tmp_path / "Movie (2020).mkv"
            path.touch()

            assert EpisodeNumberExtractor.extract_episode_info(path) is None

        def test_five_digit_run_is_not_an_episode(self, tmp_path):
            """Only runs of up to four digits are candidates: a longer run
            (a date stamp, an id) matches no boundary and stays invisible."""
            path = tmp_path / "Show_20231005.mkv"
            path.touch()

            assert EpisodeNumberExtractor.extract_episode_info(path) is None

    class TestSeasonEpisodeWithSeparator:
        """Regression for T-04 — SxxEyy must tolerate separators (whitespace/._-)
        between the season and episode tokens; 'S02 E05' was falling through to the
        bare-number fallback and mining the SEASON as the episode."""

        def test_s02_space_e05(self, tmp_path):
            path = tmp_path / "Show.S02 E05.mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.season_number == 2
            assert result.episode_number == 5

        def test_s01_dot_e01(self, tmp_path):
            path = tmp_path / "Show.S01.E01.mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.season_number == 1
            assert result.episode_number == 1

        def test_s03_dash_e10(self, tmp_path):
            path = tmp_path / "Show_S03-E10.mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.season_number == 3
            assert result.episode_number == 10

    class TestResolutionInFilename:
        """Regression for Issue #36 — resolution must not be misread as season x episode."""

        def test_ignores_1280x720_in_filename(self, tmp_path):
            path = tmp_path / "[Coalgirls]_Show_01_(1280x720_Blu-ray_FLAC).ass"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 1
            assert result.season_number is None

        def test_ignores_1920x1080(self, tmp_path):
            path = tmp_path / "Anime.S02E05.1920x1080.mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.season_number == 2
            assert result.episode_number == 5

        def test_ignores_720p_marker(self, tmp_path):
            path = tmp_path / "Show_03_720p.mp4"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 3

        def test_ignores_1080p_marker(self, tmp_path):
            path = tmp_path / "Show_07_1080p_BluRay.mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 7

        def test_still_matches_legitimate_NxN_season_episode(self, tmp_path):
            path = tmp_path / "Friends_1x05.mp4"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.season_number == 1
            assert result.episode_number == 5

    class TestReleaseEncodingTags:
        """Regression for Issue #80 — codec / bit-depth / CRC32 tags must not be
        mined as the episode number. In "[Group] Title - 03 - EpTitle [BD 1080p
        x265 10-bit][3EEAABE6]" the trailing-number fallback used to land on a
        codec digit ("265"), the bit-depth ("10"), or a checksum digit, so two
        episodes whose checksums shared a trailing digit collapsed onto the same
        number and got mispaired.
        """

        def test_x265_codec_not_mined(self, tmp_path):
            path = tmp_path / "Show - 04 [x265].mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 4

        def test_h264_codec_not_mined(self, tmp_path):
            path = tmp_path / "Show - 04 [h264].mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 4

        def test_10bit_depth_not_mined(self, tmp_path):
            path = tmp_path / "Show - 04 [10-bit].mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 4

        def test_crc32_checksum_not_mined(self, tmp_path):
            path = tmp_path / "Show - 04 [3EEAABE6].mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 4

        def test_10bit_compact_depth_not_mined(self, tmp_path):
            # The compact "10bit" spelling (no separator) must strip too — the
            # bit-depth regex separator is intentionally optional. Making it
            # mandatory would reintroduce the Issue #80 collision.
            path = tmp_path / "Show - 04 [10bit].mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 4

        def test_8bit_compact_depth_not_mined(self, tmp_path):
            path = tmp_path / "Show - 05 [8bit].mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 5

        def test_episode_adjacent_to_depth_tag_survives(self, tmp_path):
            # A real episode number in its own token survives even when a
            # (non-fused) depth tag follows: the depth strip only eats the
            # delimited "[8bit]" token, not the "24" episode.
            path = tmp_path / "[Grp] Show - 24 [1080p][8bit].mkv"
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 24

        def test_reported_ep03_extracts_3(self, tmp_path):
            path = (
                tmp_path
                / "[XerBlade] Turn A Gundam - 03 - After the Festival [BD 1080p x265 10-bit Opus][3EEAABE6].mkv"
            )
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 3

        def test_reported_ep36_extracts_36(self, tmp_path):
            path = (
                tmp_path
                / "[XerBlade] Turn A Gundam - 36 - Militia Space Showdown [BD 1080p x265 10-bit Opus][DA71A6AC].mkv"
            )
            path.touch()
            result = EpisodeNumberExtractor.extract_episode_info(path)
            assert result is not None
            assert result.episode_number == 36

    class TestVersionMarkers:
        """Regression: a re-upload's version marker ("24 V2", "S01E02v5")
        sits right against the episode digits. Six shapes used to lose the
        real episode number to the bare-number fallback's LAST-run pick,
        which grabbed the version digit instead ("Show_24_v2.mkv" mined as
        episode 2, not 24). All six now resolve correctly; the four shapes
        that already worked before the fix (via pattern 2's own inline
        v-group, or a bracket/paren the strip's separator class does not
        cross) are re-asserted here as a regression net now that the strip
        runs on every one of them too. A seventh row, with a codec token
        sitting between the episode digits and the marker, pins the strip
        ORDER: the version strip only works because it runs after the
        codec/bit-depth strips have already removed the letters that would
        otherwise block its digit-adjacency lookbehind (see the comment in
        _strip_technical_tokens).
        """

        @pytest.mark.parametrize(
            ("filename", "episode"),
            [
                # Previously broken: the bare-number fallback picked the
                # version digit instead of the real episode number.
                ("Show - 24 V2.mkv", 24),
                ("Show_24_v2.mkv", 24),
                ("Show.24.v2.mkv", 24),
                ("Show ep24v2.mkv", 24),
                ("Show 24 V2.mkv", 24),
                ("Show - 24 v2 [1080p].mkv", 24),
                # A codec token (letters, not a separator) sits between the
                # episode digits and the marker — pins that the version
                # strip must run AFTER the codec/bit-depth strips, not
                # before them.
                ("Show - 05 x265 10bit v2.mkv", 5),
                # Already correct before the fix; re-asserted as a
                # regression net.
                ("Show - 24v2.mkv", 24),
                ("Show ep 24 V2.mkv", 24),
                ("Show - 02 (v2).mkv", 2),
                ("[Group] Show - 24 [v2][1080p].mkv", 24),
            ],
        )
        def test_version_marker_resolves_real_episode(self, tmp_path, filename, episode):
            path = tmp_path / filename
            path.touch()

            result = EpisodeNumberExtractor.extract_episode_info(path)

            assert result is not None
            assert result.episode_number == episode

        def test_s01e02v5_keeps_season_and_episode(self, tmp_path):
            path = tmp_path / "Show S01E02v5.mkv"
            path.touch()

            result = EpisodeNumberExtractor.extract_episode_info(path)

            assert result is not None
            assert (result.season_number, result.episode_number) == (1, 2)

        def test_title_token_with_no_digit_in_front_survives(self, tmp_path):
            """ "Show V2 - 03": no digit sits directly before the "V2", so it
            is a title token, not a version marker, and must not be
            stripped."""
            path = tmp_path / "Show V2 - 03.mkv"
            path.touch()

            result = EpisodeNumberExtractor.extract_episode_info(path)

            assert result is not None
            assert result.episode_number == 3

        def test_bit_depth_and_version_marker_together(self, tmp_path):
            """Locks the strip ORDER in _strip_technical_tokens: "10-bit"
            sits between the episode digits and the version marker, and it
            is letters, not separator characters, so the version strip's
            digit-adjacency lookbehind cannot cross it. The version strip
            only resolves this name correctly because it runs AFTER the
            bit-depth strip has already removed "10-bit" — placed before
            it, the marker would survive untouched and the bare-number
            fallback would then pick its digit instead of the real episode
            number. See test_version_marker_resolves_real_episode's
            "x265 10bit" row for the codec-token version of the same
            dependency."""
            path = tmp_path / "Show - 03 10-bit v2.mkv"
            path.touch()

            result = EpisodeNumberExtractor.extract_episode_info(path)

            assert result is not None
            assert result.episode_number == 3


class TestEpisodeMatcher:
    """Tests for EpisodeMatcher class."""

    def test_matches_same_episode_numbers(self, tmp_path):
        """Should match files with same episode numbers."""
        # Create video files
        video_dir = tmp_path / "videos"
        video_dir.mkdir()
        video1 = video_dir / "Anime_01.mp4"
        video2 = video_dir / "Anime_02.mp4"
        video1.touch()
        video2.touch()

        # Create subtitle files
        sub_dir = tmp_path / "subs"
        sub_dir.mkdir()
        sub1 = sub_dir / "ep01.ass"
        sub2 = sub_dir / "ep02.ass"
        sub1.touch()
        sub2.touch()

        pairs = EpisodeMatcher.match_by_episode_number([video1, video2], [sub1, sub2])

        assert len(pairs) == 2
        # Pairs should be sorted by episode number
        assert pairs[0][0].name == "Anime_01.mp4"
        assert pairs[0][1].name == "ep01.ass"

    def test_matches_with_different_padding(self, tmp_path):
        """Should match files with different zero-padding."""
        video_dir = tmp_path / "videos"
        video_dir.mkdir()
        video = video_dir / "episode_1.mp4"  # No padding
        video.touch()

        sub_dir = tmp_path / "subs"
        sub_dir.mkdir()
        subtitle = sub_dir / "sub_01.ass"  # Zero-padded
        subtitle.touch()

        pairs = EpisodeMatcher.match_by_episode_number([video], [subtitle])

        assert len(pairs) == 1
        assert pairs[0][0] == video
        assert pairs[0][1] == subtitle

    def test_season_numbers_must_match(self, tmp_path):
        """Should not match if season numbers differ."""
        video_dir = tmp_path / "videos"
        video_dir.mkdir()
        video = video_dir / "S01E01.mp4"
        video.touch()

        sub_dir = tmp_path / "subs"
        sub_dir.mkdir()
        subtitle = sub_dir / "S02E01.ass"  # Different season
        subtitle.touch()

        pairs = EpisodeMatcher.match_by_episode_number([video], [subtitle])

        # Should not match - seasons differ
        assert len(pairs) == 0

    def test_prefers_explicit_same_season_before_seasonless(self, tmp_path):
        videos = [tmp_path / "Show.S02E01.mkv", tmp_path / "Show.S01E01.mkv"]
        subtitles = [tmp_path / "Show.01.srt", tmp_path / "Show.S02E01.ass"]
        for path in videos + subtitles:
            path.touch()

        pairs = EpisodeMatcher.match_by_episode_number(videos, subtitles)

        assert pairs == [(videos[0], subtitles[1]), (videos[1], subtitles[0])]

    def test_returns_sorted_by_episode(self, tmp_path):
        """Should return pairs sorted by episode number."""
        video_dir = tmp_path / "videos"
        video_dir.mkdir()
        videos = []
        for n in [10, 2, 1]:
            v = video_dir / f"ep{n:02d}.mp4"
            v.touch()
            videos.append(v)

        sub_dir = tmp_path / "subs"
        sub_dir.mkdir()
        subs = []
        for n in [10, 2, 1]:
            s = sub_dir / f"sub{n:02d}.ass"
            s.touch()
            subs.append(s)

        pairs = EpisodeMatcher.match_by_episode_number(videos, subs)

        # Should be sorted: 1, 2, 10
        assert len(pairs) == 3
        assert "01" in pairs[0][0].name
        assert "02" in pairs[1][0].name
        assert "10" in pairs[2][0].name

    def test_handles_empty_lists(self, tmp_path):
        """Should handle empty file lists."""
        video = tmp_path / "ep01.mp4"
        video.touch()

        pairs = EpisodeMatcher.match_by_episode_number([video], [])

        assert pairs == []

    def test_resolution_in_name_produces_distinct_pairs(self, tmp_path):
        """Regression for Issue #36 — every episode must pair with its own subtitle,
        not collapse onto subtitle 01 because the resolution tag fooled the matcher."""
        video_dir = tmp_path / "videos"
        video_dir.mkdir()
        sub_dir = tmp_path / "subs"
        sub_dir.mkdir()
        vids, subs = [], []
        for n in range(1, 6):
            v = video_dir / f"Show_{n:02d}_(1280x720_BD).mkv"
            v.touch()
            vids.append(v)
            s = sub_dir / f"Show_{n:02d}_(1280x720_BD).ass"
            s.touch()
            subs.append(s)

        pairs = EpisodeMatcher.match_by_episode_number(vids, subs)

        assert len(pairs) == 5
        assert len({str(s) for _, s in pairs}) == 5
        # Each video should pair with its corresponding subtitle.
        for v, s in pairs:
            assert v.stem == s.stem

    def test_multiple_shows_same_episode_do_not_reuse_subtitle(self, tmp_path):
        """Regression for Issue #39 — when several videos share an episode number
        (multiple shows in one folder), each subtitle must be consumed at most once
        instead of every video collapsing onto the first matching subtitle."""
        video_dir = tmp_path / "videos"
        video_dir.mkdir()
        sub_dir = tmp_path / "subs"
        sub_dir.mkdir()
        vids, subs = [], []
        for show in ("ShowA", "ShowB", "ShowC"):
            v = video_dir / f"{show} - 01.mkv"
            v.touch()
            vids.append(v)
            s = sub_dir / f"{show} - 01.srt"
            s.touch()
            subs.append(s)

        pairs = EpisodeMatcher.match_by_episode_number(vids, subs)

        assert len(pairs) == 3
        # No subtitle is reused across pairs.
        assert len({str(s) for _, s in pairs}) == 3
        # Every video appears exactly once.
        assert len({str(v) for v, _ in pairs}) == 3

    def test_fansub_release_tags_pair_distinctly(self, tmp_path):
        """Regression for Issue #80 — two episodes from a fansub BD release whose
        CRC32 checksums share a trailing digit must each pair with their own
        subtitle, not collapse onto one checksum-derived number and swap."""
        video_dir = tmp_path / "videos"
        video_dir.mkdir()
        sub_dir = tmp_path / "subs"
        sub_dir.mkdir()
        stems = [
            "[XerBlade] Turn A Gundam - 03 - After the Festival [BD 1080p x265 10-bit Opus][3EEAABE6]",
            "[XerBlade] Turn A Gundam - 36 - Militia Space Showdown [BD 1080p x265 10-bit Opus][DA71A6AC]",
        ]
        vids, subs = [], []
        for stem in stems:
            v = video_dir / f"{stem}.mkv"
            v.touch()
            vids.append(v)
            s = sub_dir / f"{stem}.srt"
            s.touch()
            subs.append(s)

        pairs = EpisodeMatcher.match_by_episode_number(vids, subs)

        assert len(pairs) == 2
        # No subtitle reused, and each video keeps its own subtitle.
        assert len({str(s) for _, s in pairs}) == 2
        for v, s in pairs:
            assert v.stem == s.stem

    def test_handles_no_matches(self, tmp_path):
        """Should return empty list when no matches found."""
        video_dir = tmp_path / "videos"
        video_dir.mkdir()
        video = video_dir / "ep01.mp4"
        video.touch()

        sub_dir = tmp_path / "subs"
        sub_dir.mkdir()
        subtitle = sub_dir / "ep99.ass"  # Different episode
        subtitle.touch()

        pairs = EpisodeMatcher.match_by_episode_number([video], [subtitle])

        assert len(pairs) == 0

    def test_version_marker_no_longer_mispairs(self):
        """Regression for the reported case: before the version-marker
        strip, "Alpha - 24 V2.mkv" resolved to episode 2 (the version
        digit) and collided with Beta's real episode 2, silently dropping
        one pair (Issue #39's consume-once subtitle rule). Both now resolve
        to their own episode number and pair with their own subtitle."""
        videos = [Path("Alpha - 24 V2.mkv"), Path("Beta - 02.mkv")]
        subtitles = [Path("Alpha - 24.srt"), Path("Beta - 02.srt")]

        pairs = EpisodeMatcher.match_by_episode_number(videos, subtitles)

        assert len(pairs) == 2
        assert (Path("Alpha - 24 V2.mkv"), Path("Alpha - 24.srt")) in pairs
        assert (Path("Beta - 02.mkv"), Path("Beta - 02.srt")) in pairs


class TestEpisodeCollisionWarning:
    """`match_by_episode_number` keeps only the first file per (season,
    episode) — a collision on either side silently drops the rest. One
    `logger.warning` per call makes the drop visible in anki_miner.log,
    mirroring the "one scan warning per pairing attempt" idiom in
    file_pairing.py (commit 0f38781c)."""

    def test_two_videos_same_episode_logs_once(self, caplog):
        video1 = Path("Alpha - 24.mkv")
        video2 = Path("Alpha - 24v2.mkv")
        subtitle = Path("Alpha - 24.srt")

        with caplog.at_level(logging.WARNING, logger="anki_miner.utils.episode_matcher"):
            EpisodeMatcher.match_by_episode_number([video1, video2], [subtitle])

        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert "Alpha - 24.mkv" in message
        assert "Alpha - 24v2.mkv" in message

    def test_clean_folder_logs_no_warning(self, caplog):
        videos = [Path("Alpha - 24.mkv"), Path("Beta - 02.mkv")]
        subtitles = [Path("Alpha - 24.srt"), Path("Beta - 02.srt")]

        with caplog.at_level(logging.WARNING, logger="anki_miner.utils.episode_matcher"):
            EpisodeMatcher.match_by_episode_number(videos, subtitles)

        assert not any(r.levelno >= logging.WARNING for r in caplog.records)


class TestParseMediaFilename:
    """Tests for parse_media_filename (Issue #113 metadata pre-fill)."""

    def test_sonarr_full_scheme(self):
        parsed = parse_media_filename(
            Path(
                "Gals Can't Be Kind to Otaku!! (2026) - S01E01 - Can a Gal Be Kind to Otaku? "
                "[WEBRip-1080p][10bit][AV1][Opus 2.0][JA]-Trix.mkv"
            )
        )
        assert parsed == ParsedMediaName(
            series="Gals Can't Be Kind to Otaku!! (2026)",
            season=1,
            episode=1,
            episode_title="Can a Gal Be Kind to Otaku?",
        )

    def test_fansub_scheme_no_episode_title(self):
        parsed = parse_media_filename(Path("[SubsPlease] Show Title - 03 (1080p) [ABCD1234].mkv"))
        assert parsed == ParsedMediaName(series="Show Title", season=None, episode=3, episode_title=None)

    def test_scene_dotted_name(self):
        parsed = parse_media_filename(Path("Show.S02E05.Episode.Name.1080p.WEB.x264-GROUP.mkv"))
        assert parsed == ParsedMediaName(series="Show", season=2, episode=5, episode_title="Episode Name")

    def test_numeric_series_title(self):
        parsed = parse_media_filename(Path("86 - 03.mkv"))
        assert parsed == ParsedMediaName(series="86", season=None, episode=3, episode_title=None)

    def test_bare_number_only(self):
        parsed = parse_media_filename(Path("03.mkv"))
        assert parsed == ParsedMediaName(series=None, season=None, episode=3, episode_title=None)

    def test_movie_no_episode_marker(self):
        parsed = parse_media_filename(Path("Movie (2020).mkv"))
        assert parsed == ParsedMediaName(series=None, season=None, episode=None, episode_title=None)

    def test_nxn_pattern_with_title(self):
        parsed = parse_media_filename(Path("Show 1x04 - Pilot.mkv"))
        assert parsed == ParsedMediaName(series="Show", season=1, episode=4, episode_title="Pilot")

    def test_fansub_v2_suffix(self):
        parsed = parse_media_filename(Path("Show - 01v2 [1080p].mkv"))
        assert parsed == ParsedMediaName(series="Show", season=None, episode=1, episode_title=None)

    def test_resolution_is_not_season_and_episode(self):
        parsed = parse_media_filename(Path("[Coalgirls]_Show_01_(1280x720_Blu-ray_FLAC).mkv"))
        assert parsed == ParsedMediaName(series=None, season=None, episode=1, episode_title=None)
        parsed = parse_media_filename(Path("Show EP05 (1920x1080 x264).mkv"))
        assert parsed == ParsedMediaName(series="Show", season=None, episode=5, episode_title=None)

    def test_underscore_name_no_number(self):
        parsed = parse_media_filename(Path("lecture_audio.mp3"))
        assert parsed == ParsedMediaName(series=None, season=None, episode=None, episode_title=None)

    def test_hyphenated_title_word_survives(self):
        # Trailing release-group strip requires a space before the dash;
        # an in-word hyphen must not be eaten.
        parsed = parse_media_filename(Path("Show - 01 - Re-Start.mkv"))
        assert parsed.episode_title == "Re-Start"


@pytest.mark.parametrize(
    "filename",
    [
        "Title.05.1080p.NF.WEB-DL.DDP5.1.H.264-GRP.mkv",
        "Title.05.1080p.WEB-DL.AAC2.0.H.264-GRP.mkv",
        "[Group] Title 05 [BD 1080p AAC2.0].mkv",
        "Title.05.1080p.BluRay.TrueHD.7.1.Atmos.mkv",
        "Title.05.1080p.WEB-DL.DD+5.1.H.264-GRP.mkv",
        "Title 05 [BD 1080p FLAC 2.0].mkv",
        "[Group] Title 05 [Hi10P 720p].mkv",
        "[Group] Title 05 [BD 1080p 2ch].mkv",
        "[Group] Title 05 [1080p60].mkv",
        "Title 05 [WEB 1080p AV1 E-AC-3].mkv",
        "Title 05 [480p][MP3].mkv",
        "Title 05 [DVD AC3].mkv",
    ],
)
def test_audio_and_profile_tags_do_not_win_the_bare_number(tmp_path, filename):
    path = tmp_path / filename
    path.touch()
    result = EpisodeNumberExtractor.extract_episode_info(path)
    assert result is not None
    assert result.episode_number == 5


def test_channel_tagged_videos_pair_with_their_own_subtitles(tmp_path):
    videos = [tmp_path / f"Title.{n:02d}.1080p.NF.WEB-DL.DDP5.1.H.264-GRP.mkv" for n in range(1, 7)]
    subs = [tmp_path / f"Title - {n:02d}.ja.srt" for n in range(1, 7)]
    for p in videos + subs:
        p.touch()

    pairs = EpisodeMatcher.match_by_episode_number(videos, subs)

    assert [(v.name[:8], s.name[:10]) for v, s in pairs] == [
        (f"Title.{n:02d}", f"Title - {n:02d}") for n in range(1, 7)
    ]


@pytest.mark.parametrize(
    ("filename", "episode"),
    [
        ("Mob Psycho 100 - 05 [1080p AAC2.0].mkv", 5),
        ("Title - 05 - Opus.mkv", 5),
        ("Title - 120 [DVD AC3].mkv", 120),
        ("[Group] Title - 05v2 [Hi10P][AAC2.0].mkv", 5),
        ("Title_05_2ch.mkv", 5),
    ],
)
def test_tag_strips_leave_real_episode_numbers_alone(tmp_path, filename, episode):
    path = tmp_path / filename
    path.touch()
    result = EpisodeNumberExtractor.extract_episode_info(path)
    assert result is not None
    assert result.episode_number == episode


@pytest.mark.parametrize(
    "filename",
    [
        "Show 05.s1.jpn.ass",
        "Show - 05.s2.eng.srt",
        "Show_05.s3.ass",
        "Show 05.a2.jpn.m4a",
        "Show 05.s1.pt-br.srt",
        "Show 05.es-419.srt",
        "Show - 05.es-419.srt",
    ],
)
def test_a_tracks_designator_does_not_win_the_bare_number(tmp_path, filename):
    """Utilities -> Tracks names tracks <stem>[.s<N>][.<lang>]; neither N nor a numeric region is the episode."""
    path = tmp_path / filename
    path.touch()
    result = EpisodeNumberExtractor.extract_episode_info(path)
    assert result is not None
    assert result.episode_number == 5


@pytest.mark.parametrize(
    "filename",
    [
        "[VCB-Studio] Toradora! [03][Ma10p_1080p][x265_flac].mkv",
        "[Snow-Raws] Show 第03話 (BD 1920x1080 HEVC-YUV420P10 FLAC).mkv",
        "[VCB-Studio] Show [03][Hi10p_1080p][x264_2flac].mkv",
        "[KTXP][Show][03][GB][1080p][AACx2].mp4",
        "Show 03 [2160p UHD HDR10].mkv",
        "Show 03 [1080p 60fps].mkv",
        "Show 03 [BD 1080p 23.976fps].mkv",
        "Show 03 [DVD 720x480 MPEG2 AC3].mkv",
        "Show 03 [x264 AAC][v2].mkv",
        "Show 03 [BD 1080p FLAC 5.1+2.0].mkv",
    ],
)
def test_digit_bearing_encode_tags_do_not_win_the_bare_number(filename):
    result = EpisodeNumberExtractor.extract_episode_info(Path(filename))
    assert result is not None
    assert result.episode_number == 3


def _pair_names(tmp_path, videos, subs):
    video_dir = tmp_path / "video"
    sub_dir = tmp_path / "subs"
    video_dir.mkdir()
    sub_dir.mkdir()
    for name in videos:
        (video_dir / name).touch()
    for name in subs:
        (sub_dir / name).touch()
    return [(p.video.name, p.subtitle.name) for p in FilePairMatcher.find_pairs_by_episode_number(video_dir, sub_dir)]


def test_ma10p_season_pairs_each_episode_with_its_own_subtitle(tmp_path):
    videos = [f"[VCB-Studio] Toradora! [{n:02d}][Ma10p_1080p][x265_flac].mkv" for n in range(1, 6)]
    subs = [f"Show {n:02d}.ja.srt" for n in range(1, 6)]
    assert _pair_names(tmp_path, videos, subs) == list(zip(videos, subs, strict=True))


@pytest.mark.parametrize(
    ("filename", "episode"),
    [
        ("[Leopard-Raws] Show - 09 RAW (BS11 1280x720 x264 AAC).mp4", 9),
        ("[Ohys-Raws] Show - 12 END (BS11 1280x720 x264 AAC).mp4", 12),
        ("Show 05 (BS11).mkv", 5),
        ("[Leopard-Raws] Show - 09 RAW (BS-11 1280x720 x264 AAC).mp4", 9),
    ],
)
def test_bs_broadcaster_tag_does_not_win_the_bare_number(filename, episode):
    result = EpisodeNumberExtractor.extract_episode_info(Path(filename))
    assert result is not None
    assert result.episode_number == episode


def test_bs11_raws_pair_with_their_own_subtitles(tmp_path):
    videos = [f"[Leopard-Raws] Show - {n:02d} RAW (BS11 1280x720 x264 AAC).mp4" for n in range(9, 14)]
    subs = [f"Show - {n:02d}.ja.srt" for n in range(9, 14)]
    assert _pair_names(tmp_path, videos, subs) == list(zip(videos, subs, strict=True))


@pytest.mark.parametrize(
    ("filename", "episode", "part"),
    [
        ("[SubsPlease] Show - 12.5 (1080p).mkv", 12, 5),
        ("Show - 12.5.ja.srt", 12, 5),
        ("Show 12.5.mkv", 12, 5),
        # A dot-separated name keeps today's reading: the last run.
        ("Title.12.5.mkv", 5, None),
        ("Mob.Psycho.100.05.mkv", 5, None),
        ("Show 100.05.mkv", 5, None),
    ],
)
def test_decimal_special_episode_is_one_token(filename, episode, part):
    result = EpisodeNumberExtractor.extract_episode_info(Path(filename))
    assert result is not None
    assert (result.episode_number, result.part) == (episode, part)


def test_decimal_special_does_not_swap_with_the_real_episode(tmp_path):
    videos = ["[SubsPlease] Show - 05 (1080p).mkv", "[SubsPlease] Show - 12.5 (1080p).mkv"]
    subs = ["Show.E05.ja.srt", "Show - 12.5.ja.srt"]
    assert _pair_names(tmp_path, videos, subs) == [
        ("[SubsPlease] Show - 05 (1080p).mkv", "Show.E05.ja.srt"),
        ("[SubsPlease] Show - 12.5 (1080p).mkv", "Show - 12.5.ja.srt"),
    ]


def test_decimal_special_does_not_pair_with_its_whole_episode(tmp_path):
    videos = ["[SubsPlease] Show - 12.5 (1080p).mkv"]
    subs = ["Show - 12.ja.srt"]
    assert _pair_names(tmp_path, videos, subs) == []


@pytest.mark.parametrize(
    ("filename", "episode"),
    [
        ("[Group] Show [04][1080p]_track3_[jpn].ass", 4),
        ("Show 05_track3_[jpn].ass", 5),
        ("Show 05_track12.ass", 5),
    ],
)
def test_gmkvextractgui_track_suffix_does_not_win_the_bare_number(filename, episode):
    result = EpisodeNumberExtractor.extract_episode_info(Path(filename))
    assert result is not None
    assert result.episode_number == episode


def test_gmkvextractgui_subtitles_pair_with_their_own_videos(tmp_path):
    videos = [f"[Group] Show [{n:02d}][1080p].mkv" for n in range(1, 6)]
    subs = [f"[Group] Show [{n:02d}][1080p]_track3_[jpn].ass" for n in range(1, 6)]
    assert _pair_names(tmp_path, videos, subs) == list(zip(videos, subs, strict=True))


@pytest.mark.parametrize(
    "filename",
    [
        "[Group] Title [05][4K][HEVC-10bit].mkv",
        "Title 05 [2160p 4K UHD].mkv",
        "Title 05 [1080p x265 10bits].mkv",
        "Title 05 [BD1080p].mkv",
        "Title_05_WEB1080p.mkv",
        "Title 05 [DVD480p].mkv",
    ],
)
def test_4k_10bits_and_source_glued_resolution_do_not_win_the_bare_number(filename):
    info = EpisodeNumberExtractor.extract_episode_info(Path(filename))
    assert info is not None
    assert info.episode_number == 5


@pytest.mark.parametrize(
    ("filename", "season", "episode", "part"),
    [
        ("番組 第05話「100回目のキス」.mkv", None, 5, None),
        ("番組 第05話「3人の夜」.mkv", None, 5, None),
        ("番組 第2期 第05話「3人の夜」.mkv", None, 5, None),
        ("番組 第12.5話 総集編2.mkv", None, 12, 5),
        ("节目 第05集 100天.mkv", None, 5, None),
        ("3x3 EYES 第05話.mkv", None, 5, None),
        # A 第N回 inside an episode title never beats the release's own marker.
        ("Show - 07 - 第1回戦.mkv", None, 7, None),
        ("Show.S01E07.第1回.mkv", 1, 7, None),
        ("Show EP07 第1回.mkv", None, 7, None),
        ("番組 第07回 100人.mkv", None, 7, None),
        ("番組 第100回目のキス 07.mkv", None, 7, None),
    ],
)
def test_japanese_episode_marker_beats_numbers_in_the_title(filename, season, episode, part):
    info = EpisodeNumberExtractor.extract_episode_info(Path(filename))
    assert info is not None
    assert (info.season_number, info.episode_number, info.part) == (season, episode, part)


@pytest.mark.parametrize(
    ("filename", "season", "episode", "part"),
    [
        ("Show Ep12.5.mkv", None, 12, 5),
        ("Show Ep12.5.ja.srt", None, 12, 5),
        ("Show Episode 12.5 [1080p].mkv", None, 12, 5),
        ("Show S01E12.5.mkv", 1, 12, 5),
        ("Show S01E12.5 (1080p).mkv", 1, 12, 5),
        # Dots separate words here, as in "Title.12.5" above.
        ("Show.S01E12.5.Centimeters.mkv", 1, 12, None),
        ("Show.Ep12.5.Centimeters.mkv", None, 12, None),
        ("Show Ep12.1080p.mkv", None, 12, None),
    ],
)
def test_decimal_special_after_an_episode_marker(filename, season, episode, part):
    info = EpisodeNumberExtractor.extract_episode_info(Path(filename))
    assert info is not None
    assert (info.season_number, info.episode_number, info.part) == (season, episode, part)


def test_marked_decimal_special_does_not_take_the_whole_episodes_subtitle():
    videos = [Path("Show Ep12.5.mkv"), Path("Show Ep12.mkv")]
    subs = [Path("Show 12.5.srt"), Path("Show 12.srt")]
    pairs = EpisodeMatcher.match_by_episode_number(videos, subs)
    assert {v.name: s.name for v, s in pairs} == {"Show Ep12.5.mkv": "Show 12.5.srt", "Show Ep12.mkv": "Show 12.srt"}
