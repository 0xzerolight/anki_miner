"""Episode number extraction and matching for video/subtitle pairs."""

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

_RESOLUTION = re.compile(r"\d{3,4}[xX]\d{3,4}")


@dataclass
class EpisodeInfo:
    """Information extracted from episode filename."""

    file_path: Path
    episode_number: int
    season_number: int | None = None
    #: The digit after the point of a decimal special ("12.5" -> 5); None for
    #: an ordinary episode. 12.5 is its own episode, never 12 or 5.
    part: int | None = None

    @property
    def filename(self) -> str:
        """Get filename."""
        return self.file_path.name


def _strip_technical_tokens(name: str) -> str:
    """Strip technical metadata that confuses episode-number regexes.

    Resolution tokens like "1280x720" otherwise get parsed as
    season=1280, episode=720 by the NxN pattern (Issue #36).
    """
    name = _RESOLUTION.sub("", name)
    # Utilities -> Tracks names several ticked tracks of one kind
    # "<stem>.s2.jpn" / "<stem>.a1"; that track number would otherwise win
    # the trailing-number fallback and pair episode 1's file with episode 2.
    name = re.sub(r"\.[sa]\d{1,2}(?:\.[a-z]{2,3}(?:-[a-z0-9]{1,8})*)?$", "", name)
    # A lone ticked subtitle is "<stem>.<lang>"; a numeric region ("es-419")
    # would win the same fallback and pair episode 5's file as episode 419.
    name = re.sub(r"\.[a-z]{2,3}-\d{3}$", "", name)
    # gMKVExtractGUI names an extracted track "<stem>_track3_[jpn]"; the
    # track number is the same in every episode and would win that fallback.
    name = re.sub(r"_track\d{1,3}(?:_\[[^\]]*\])*$", "", name)
    # Use explicit non-alphanumeric boundaries rather than \b: \b does not
    # fire between an underscore and a digit (both are word chars), so
    # "Show_03_720p" kept "720p" — which the old consuming BARE_NUMBER regex
    # silently skipped but the lookahead form would mine as episode 720.
    # The optional 2-3 digits are a frame rate glued to the resolution
    # ("1080p60"); left in, the bare-number fallback mined it as episode 60.
    # The source can be glued to the front ("BD1080p"), and "4K" is one too.
    name = re.sub(
        r"(?<![0-9A-Za-z])(?:(?:bd|dvd|web|tv)?\d{3,4}[pi](?:\d{2,3})?|[248]k)(?![0-9A-Za-z])",
        "",
        name,
        flags=re.IGNORECASE,
    )
    # Strip release-encoding tags whose embedded digits otherwise win the
    # trailing-number fallback (Issue #80): video codec (x264/x265/h264/
    # h265/av1/vp9), color bit-depth (10-bit/8bit), and the 8-hex CRC32
    # checksum fansub groups append, e.g. "[3EEAABE6]". In the standard
    # "[Group] Title - 03 - EpTitle [BD 1080p x265 10-bit][3EEAABE6]" format
    # the real episode ("- 03 -") otherwise loses to "265", "10", or a
    # checksum digit, collapsing distinct episodes onto one number and
    # mispairing them. All three strips are required: any one left in leaves
    # a different trailing junk number that re-triggers the collision.
    name = re.sub(r"(?<![0-9A-Za-z])(?:[xh]\.?26[45]|av1|vp9)(?![0-9A-Za-z])", "", name, flags=re.IGNORECASE)
    name = re.sub(r"(?<![0-9A-Za-z])\d{1,2}[\s._-]?bits?(?![0-9A-Za-z])", "", name, flags=re.IGNORECASE)
    name = re.sub(r"[\[(][0-9A-Fa-f]{8}[\])]", "", name)
    # Digit-bearing audio and profile tags win the same trailing-number
    # fallback: a channel layout after an audio codec ("AAC2.0", "DDP5.1",
    # "TrueHD.7.1" -> 0 or 1; a dual "FLAC 5.1+2.0"), a channel count ("2ch"), the Hi10P profile,
    # and the AC-3 / E-AC-3 / MP3 codec names. The layout is stripped only
    # together with its codec, so a bare "5.1" or an episode title word such
    # as "Opus" is left alone. The codec+layout strip must run first so
    # "E-AC-3 5.1" goes as one token.
    name = re.sub(
        r"(?<![0-9A-Za-z])(?:e-?ac-?3|ac-?3|aac|dd\+?|ddp|flac|opus|truehd|dts(?:-?hd)?(?:[\s._-]?ma)?|l?pcm)"
        r"[\s._-]?[1-7][\s._][01](?:\+[1-7][\s._][01])*(?![0-9A-Za-z])",
        "",
        name,
        flags=re.IGNORECASE,
    )
    name = re.sub(
        r"(?<![0-9A-Za-z])(?:\d(?:\.\d)?ch|hi10p?|e-?ac-?3|ac-?3|mp3)(?![0-9A-Za-z])", "", name, flags=re.IGNORECASE
    )
    # More digit-bearing encode tags for the same fallback: the Main 10 /
    # Main 4:4:4 10 profiles ("Ma10p", "Ma444-10p"), a pixel format
    # ("YUV420P10"), "HDR10", a frame rate ("60fps", "23.976fps"), "MPEG2",
    # and an audio track count glued to its codec ("2flac", "AACx2").
    name = re.sub(
        r"(?<![0-9A-Za-z])(?:ma(?:444-?)?10p|yuv4\d\dp\d{1,2}|hdr10\+?|\d{2,3}(?:\.\d{1,3})?fps|mpeg-?[124]"
        r"|\d(?:flac|aac|ac3|dts)|(?:flac|aac)x\d)(?![0-9A-Za-z])",
        "",
        name,
        flags=re.IGNORECASE,
    )
    # A BS satellite channel tag in a raw's broadcast note ("(BS11 1280x720
    # x264 AAC)") would win the same fallback: "Show - 09 RAW (BS11 ...)" has
    # no fansub slot (the RAW word sits after the number) and read as 11.
    name = re.sub(r"(?<![0-9A-Za-z])BS-?\d{1,2}(?![0-9A-Za-z])", "", name)
    # A re-upload's version marker ("24 V2", "24_v2", "S01E02v5") sits
    # directly against the episode digits, so an unstripped name lets the
    # bare-number fallback's LAST-run pick (BARE_NUMBER, below) grab the
    # version digit instead of the real episode number — "Show_24_v2.mkv"
    # used to mine as episode 2. The lookbehind requires a digit
    # immediately (past only separator chars) before the marker, so a title
    # token with no digit in front — "Show V2 - 03" — is left alone.
    # MUST run after the codec/bit-depth strips above, not before: a codec
    # or bit-depth token can sit between the episode digits and the marker
    # ("05 x265 10bit v2"), and those tokens are letters, not separator
    # characters, so the lookbehind cannot cross them until that token is
    # already gone. Run this strip first and the marker survives untouched
    # (it gets exactly one `re.sub` pass, never a second chance), the codec/
    # bit-depth strips then expose "05   v2" too late for any pattern to
    # notice, and the bare-number fallback picks the "2" from "v2" instead
    # of the real episode number. Locked by
    # test_bit_depth_and_version_marker_together and the "x265 10bit" row of
    # test_version_marker_resolves_real_episode, both in
    # test_episode_matcher.py.
    name = re.sub(r"(?<=\d)[\s._-]*[vV]\d{1,2}(?![0-9A-Za-z])", "", name)
    # A version marker in its own bracket ("[x264 AAC][v2]") has no digit
    # before it, but a bracket holding only "v2" is never a title word.
    name = re.sub(r"[\[(][vV]\d{1,2}[\])]", "", name)
    return name


class EpisodeNumberExtractor:
    """Extract episode numbers from filenames using regex patterns."""

    # Just numbers: 01, 001, 1 (at boundaries or after non-digits). Last-resort
    # fallback handled separately (findall + LAST match) so numeric show titles
    # like "86", "Mob Psycho 100", "Steins;Gate 0", "3-gatsu" don't steal the
    # episode slot from the trailing episode number. See extract_episode_info.
    #
    # The trailing boundary is a LOOKAHEAD, not a consuming class: consuming the
    # separator made non-overlapping findall skip a number that immediately
    # followed a single-char-separated number ("Title 1 2" -> ["1"], "5-6-7" ->
    # ["5","7"]), so bare[-1] picked the wrong episode. The lookahead keeps the
    # separator available to start the next match, so every run is captured.
    # Four digits, not three: a long-running show goes past 999 (One Piece is
    # past 1100, Detective Conan past 1000), and a name outside the fansub
    # release slot — "One Piece 1085.mkv", "One.Piece.1085.mkv" — has only this
    # fallback, so a 3-digit cap extracted nothing at all and the file was
    # dropped from pairing. Five digits and up stay invisible: both boundaries
    # require a non-digit, so a date stamp or an id matches nothing.
    #
    # A decimal special ("Show 12.5", SubsPlease/Erai recap episodes) is one
    # token, tried first so the fraction digit never starts a run of its own
    # (it read as episode 5 and swapped subtitles with the real episode 5).
    # Not after a dot: in a dot-separated name ("Title.12.5") the dots are
    # word separators, so that name keeps the last-run reading.
    BARE_NUMBER = r"(?<![\d.])(\d{1,4})\.(\d)(?!\d)|(?<!\d)(\d{1,4})(?!\d)"

    # The one 4-digit run that is never an episode number. A release year sits
    # after the episode as often as before it ("Show_05_(2019)"), so the
    # LAST-run pick below would take it in preference to the real episode; it
    # is skipped rather than stripped from the name, so an explicit marker
    # ("S01E2019", "Show - 2019 -") still resolves through PATTERNS. The band
    # ends at 2099, well above any episode count a show will reach.
    YEAR_LIKE = r"(?:19|20)\d{2}"

    # Regex patterns for common episode naming conventions (in priority order).
    # Each is tried with re.search (FIRST match) before falling back to
    # BARE_NUMBER. The bare-number fallback is intentionally excluded here.
    PATTERNS = [
        # A decimal special after a marker: "S01E12.5". Not in a dot-separated
        # name ("Show.S01E12.5.Title"), where the dot is a word separator.
        (
            r"(?<!\.)[Ss](\d+)[\s._-]*[Ee](\d+)\.(\d)(?![0-9A-Za-z])",
            lambda m: (int(m.group(1)), int(m.group(2)), int(m.group(3))),
        ),
        # S01E01, s1e1, S01 E01, S01.E01, S01-E01 (season + episode). The
        # separator class lets "Show.S02 E05" be read as season 2 / episode 5
        # instead of falling through to BARE_NUMBER and mining the season.
        (r"[Ss](\d+)[\s._-]*[Ee](\d+)", lambda m: (int(m.group(1)), int(m.group(2)), None)),
        # Fansub release slot: "Title - 01v2 [1080p]" or "Title - 01 - Name".
        # The following delimiter is required so an internal title fragment such
        # as "- 5 Centimeters" cannot steal the episode slot. A decimal special
        # ("Title - 12.5 (1080p)") fills the slot as one token.
        (
            r"\s+-\s+(\d{1,4})(?:\.(\d))?(?:[vV]\d+)?(?=\s*(?:-|[\[(]|$))",
            lambda m: (None, int(m.group(1)), int(m.group(2)) if m.group(2) else None),
        ),
        # 第05話 / 第05集 (Japanese, Chinese). As explicit as "Ep 05", so a
        # number in the episode's title does not win the bare-number fallback.
        (
            r"第\s*(\d{1,4})(?:\.(\d))?\s*[話话集]",
            lambda m: (None, int(m.group(1)), int(m.group(2)) if m.group(2) else None),
        ),
        # 1x01, 1X01 (season x episode)
        (r"(\d+)[xX](\d+)", lambda m: (int(m.group(1)), int(m.group(2)), None)),
        # Ep12.5, Episode 12.5 (the decimal special again)
        (
            r"(?<![0-9A-Za-z.])[Ee][Pp](?:isode)?[\s._-]*(\d+)\.(\d)(?![0-9A-Za-z])",
            lambda m: (None, int(m.group(1)), int(m.group(2))),
        ),
        # Episode 01, Ep01, ep.01, episode_01 (no season)
        (
            r"(?<![0-9A-Za-z])[Ee][Pp](?:isode)?[\s._-]*(\d+)(?![0-9A-Za-z])",
            lambda m: (None, int(m.group(1)), None),
        ),
        # 第05回, last: titles use the same word for a round or a time
        # (第1回戦, 100回目), so any other marker wins over it.
        (
            r"第\s*(\d{1,4})\s*回(?![戦战目])",
            lambda m: (None, int(m.group(1)), None),
        ),
    ]

    @classmethod
    def extract_episode_info(cls, file_path: Path) -> EpisodeInfo | None:
        """Extract episode number from filename.

        Args:
            file_path: Path to video or subtitle file

        Returns:
            EpisodeInfo if episode number found, None otherwise
        """
        filename = _strip_technical_tokens(file_path.stem)

        for pattern, extractor in cls.PATTERNS:
            match = re.search(pattern, filename)
            if match:
                season, episode, part = extractor(match)
                return EpisodeInfo(file_path, episode, season, part)

        # A number attached to an embedded "ep" token belongs to the ordinary
        # word, not the episode marker (for example, "Step 3"). Prefer the
        # remaining candidates over it — but when it holds the ONLY number in
        # the name ("Step_03.mkv"), it is also the only episode candidate, so
        # fall back to the unsuppressed name rather than extracting nothing.
        suppressed = re.sub(
            r"(?<=[0-9A-Za-z])[Ee][Pp](?:isode)?[\s._-]*\d+(?![0-9A-Za-z])",
            "",
            filename,
        )

        # Last resort: bare number. Take the LAST run, not the first — numeric
        # show titles ("86 - 03", "Mob Psycho 100 - 05") put the title number
        # first and the episode number last; taking the first collapsed every
        # file in the folder onto the title number (T-04).
        bare = cls._bare_candidates(suppressed) or cls._bare_candidates(filename)
        if bare:
            episode, part = bare[-1]
            return EpisodeInfo(file_path, episode, None, part)

        return None

    @classmethod
    def _bare_candidates(cls, name: str) -> list[tuple[int, int | None]]:
        """Bare (episode, part) numbers in *name* that could be the episode, in order.

        Year-shaped runs are dropped here rather than in the suppressed/
        unsuppressed pair above, so a name whose only suppressed candidate is a
        year still falls back to the unsuppressed reading instead of resolving
        to nothing.
        """
        candidates: list[tuple[int, int | None]] = []
        for decimal, fraction, run in re.findall(cls.BARE_NUMBER, name):
            if decimal:
                candidates.append((int(decimal), int(fraction)))
            elif not re.fullmatch(cls.YEAR_LIKE, run):
                candidates.append((int(run), None))
        return candidates


def _describe_collisions(kind: str, infos: list[EpisodeInfo]) -> list[str]:
    """Describe every (season, episode) that 2+ *infos* share.

    The pairing loop below keeps only the first file per number — a video
    or subtitle collision drops the rest with no error, so this is what
    lets the drop show up in anki_miner.log instead of vanishing.
    """
    groups: dict[tuple[int | None, int, int | None], list[str]] = {}
    for info in infos:
        groups.setdefault((info.season_number, info.episode_number, info.part), []).append(info.filename)
    return [
        f"{kind} {', '.join(names)} all resolve to episode {episode}"
        + (f".{part}" if part is not None else "")
        + (f" of season {season}" if season is not None else "")
        for (season, episode, part), names in groups.items()
        if len(names) >= 2
    ]


class EpisodeMatcher:
    """Match video/subtitle files by episode number."""

    @staticmethod
    def match_by_episode_number(
        video_files: list[Path], subtitle_files: list[Path], subtitle_rank: Mapping[Path, int] | None = None
    ) -> list[tuple[Path, Path]]:
        """Match video and subtitle files by episode number.

        Matches:
        - Same episode number (1 ↔ 01)
        - If both have season, seasons must match too

        Args:
            video_files: List of video file paths
            subtitle_files: List of subtitle file paths
            subtitle_rank: What each subtitle's name says about its language,
                lowest best. It outranks the season preference: a name that
                states the season is no reason to mine another language.

        Returns:
            List of (video, subtitle) tuples sorted by episode number
        """
        # Extract episode info for all files
        video_episodes = []
        for video in video_files:
            info = EpisodeNumberExtractor.extract_episode_info(video)
            if info:
                video_episodes.append(info)

        subtitle_episodes = []
        for subtitle in subtitle_files:
            info = EpisodeNumberExtractor.extract_episode_info(subtitle)
            if info:
                subtitle_episodes.append(info)

        # One warning per call (mirrors the "one scan warning per pairing
        # attempt" idiom in file_pairing.py, commit 0f38781c): the loop below
        # keeps only the first file per (season, episode) and drops the rest
        # with no error, so a folder holding two files for the same episode
        # number silently loses one — this is the only trace of that in
        # anki_miner.log.
        collisions = _describe_collisions("videos", video_episodes) + _describe_collisions(
            "subtitles", subtitle_episodes
        )
        if collisions:
            logger.warning(
                "episode-number pairing: %s — only the first file per number is matched, the rest are skipped",
                "; ".join(collisions),
            )

        # Match by episode number. A subtitle is consumed once and never reused:
        # without this, multiple videos sharing an episode number (multiple shows
        # in one folder) all collapse onto the first matching subtitle (Issue #39).
        # Prefer an explicit same-season match before a seasonless fallback,
        # among subtitles of equal language rank.
        rank = subtitle_rank or {}
        pairs = []
        used_subtitles: set[Path] = set()
        for video_info in video_episodes:
            subtitle_candidates = sorted(
                subtitle_episodes,
                key=lambda candidate: (
                    rank.get(candidate.file_path, 0),
                    not (video_info.season_number is not None and candidate.season_number == video_info.season_number),
                ),
            )
            for subtitle_info in subtitle_candidates:
                if subtitle_info.file_path in used_subtitles:
                    continue
                # Match if episode numbers are the same (12.5 matches only 12.5)
                if video_info.episode_number == subtitle_info.episode_number and video_info.part == subtitle_info.part:
                    # If both have season numbers, they must match
                    if (
                        video_info.season_number is not None
                        and subtitle_info.season_number is not None
                        and video_info.season_number != subtitle_info.season_number
                    ):
                        continue  # Seasons don't match, skip

                    pairs.append(
                        (
                            video_info.file_path,
                            subtitle_info.file_path,
                            (video_info.episode_number, -1 if video_info.part is None else video_info.part),
                        )
                    )
                    used_subtitles.add(subtitle_info.file_path)
                    break  # Found match, move to next video

        # Sort by episode number using cached value
        pairs.sort(key=lambda p: p[2])
        # Return without the cached episode number
        return [(p[0], p[1]) for p in pairs]


_BRACKET_GROUP = re.compile(r"\[[^\]]*\]")
_SOURCE_TOKENS = re.compile(
    r"\b(?:WEB(?:-?DL|Rip)?|Blu-?Ray|BD(?:Rip)?|HDTV|DVDRip|AMZN|NF|CR)\b",
    re.IGNORECASE,
)
# Space before the dash is required so in-word hyphens ("Re-Start") survive.
_RELEASE_GROUP_TAIL = re.compile(r"\s-\s*\w+\s*$")
_EDGE_SEPARATORS = " -._"


@dataclass(frozen=True)
class ParsedMediaName:
    """Series/episode fields parsed from a release-style media filename."""

    series: str | None
    season: int | None
    episode: int | None
    episode_title: str | None


def parse_media_filename(path: Path) -> ParsedMediaName:
    """Parse series / season / episode / episode-title from a media filename.

    Heuristic, for pre-filling editable metadata fields (Issue #113) — a miss
    returns None fields, never raises. Reuses ``EpisodeNumberExtractor.PATTERNS``
    for the episode marker and splits series (before the marker) from episode
    title (after it, with release tags stripped).
    """
    stem = path.stem
    # Scene-style names separate words with dots/underscores instead of spaces.
    if " " not in stem and re.search(r"[._]", stem):
        stem = re.sub(r"[._]+", " ", stem)
    cleaned = _BRACKET_GROUP.sub(" ", stem)
    # Else the season x episode pattern reads "(1280x720" as season 1280.
    cleaned = _RESOLUTION.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()

    for pattern, extractor in EpisodeNumberExtractor.PATTERNS:
        match = re.search(pattern, cleaned)
        if match:
            season, episode, _part = extractor(match)
            series = cleaned[: match.start()].strip(_EDGE_SEPARATORS)
            title = _clean_episode_title(cleaned[match.end() :])
            return ParsedMediaName(series or None, season, episode, title or None)

    info = EpisodeNumberExtractor.extract_episode_info(path)
    if info is not None:
        return ParsedMediaName(None, info.season_number, info.episode_number, None)
    return ParsedMediaName(None, None, None, None)


def _clean_episode_title(tail: str) -> str:
    tail = _strip_technical_tokens(tail)
    tail = _SOURCE_TOKENS.sub(" ", tail)
    tail = re.sub(r"\(\s*\)", " ", tail)  # parens emptied by the strips above
    tail = re.sub(r"\s{2,}", " ", tail).strip(_EDGE_SEPARATORS)
    tail = _RELEASE_GROUP_TAIL.sub("", tail)
    return tail.strip(_EDGE_SEPARATORS)
