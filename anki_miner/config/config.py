"""Configuration classes for Anki Miner."""

import os
import tempfile
import types
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Literal, Mapping, Sequence

from .paths import ANKI_MINER_HOME

# Deliberate duplicate of anki_miner.languages.AVAILABLE_LANGUAGES: config must
# not import that package. A sync-assertion test pins the two identical.
_LANGUAGE_CODES: tuple[str, ...] = (
    "ja",
    "ko",
    "zh",
    "en",
    "ca",
    "de",
    "pt",
    "fr",
    "es",
    "it",
    "nl",
    "nb",
    "ro",
    "el",
    "fi",
    "hu",
    "hr",
    "sv",
    "pl",
    "lt",
    "da",
    "tr",
    "id",
    "ru",
    "ar",
    "th",
    "fa",
    "sl",
    "uk",
    "vi",
    "yue",
    "he",
)

# Deliberate duplicate of anki_miner.languages.SCRIPT_VARIANT_IDS, for the same
# reason as _LANGUAGE_CODES; test_stage_s_contract.py pins the two identical.
_SCRIPT_VARIANT_IDS: tuple[str, ...] = ("", "simplified", "traditional", "br", "pt")

# Enumerated fields __post_init__ resets to a default, in the order it checks
# them: field -> (accepted values, default). An unrecognised value is reset
# rather than carried into a combo lookup, which would silently leave the widget
# on whatever index it happened to hold.
_ENUM_RESETS: dict[str, tuple[frozenset[str], str]] = {
    "deck_builder_mode": (frozenset({"all", "top_n", "coverage_pct"}), "all"),
    "youtube_subtitle_source": (frozenset({"auto", "transcribe", "captions"}), "auto"),
    # A stale or hand-edited config must never pass an unsupported model name to
    # faster-whisper. The authoritative set lives in services/asr/model_manager.py;
    # duplicated here to keep config self-contained and import-free.
    "asr_model": (frozenset({"large-v3", "small"}), "large-v3"),
    # Nor an unsupported backend name through to the transcriber.
    "asr_device": (frozenset({"auto", "cuda", "cpu", "vulkan"}), "auto"),
}

# Built-in subtitle cleanup for a language whose profile ships no pattern of its
# own (ja, zh, yue): parenthesised notes, [sound effects], music marks, a speaker
# label and a dialogue dash. The Sentences panel offers them as one checkbox
# (gui/widgets/panels/sentences_settings_panel.py); the joined pattern is the
# default subtitle_regex_filter. Patterns cover half- and full-width punctuation.
SUBTITLE_CLEANUP_PIECES: tuple[str, ...] = (
    r"\([^)]*\)|（[^）]*）",
    r"\[[^\]]*\]|［[^］]*］",
    # A wave dash between two digits is a range (2〜3日), not a music mark.
    r"[♪♬♫#]+|(?<!\d)[～〜]+|[～〜]+(?!\d)",
    # A colon followed by a digit is a time (10:30) and never ends a speaker label;
    # a label itself may contain digits (男1：). Owner ruling of 2026-11-13.
    r"^[^「『:：]+[:：](?!\d)\s*",
    # A dash that opens a speaker turn ("- Hi. - Hello."): at the line start or after
    # a sentence terminator. Hyphenated words and a mid-sentence dash are untouched.
    r"(?:^|(?<=[.!?…]\s))[-–—]\s+",
)
DEFAULT_SUBTITLE_CLEANUP_PATTERN = "|".join(SUBTITLE_CLEANUP_PIECES)
# Earlier defaults of the joined pattern: the v3.10.0 one and the 2026-11-12 interim
# one. A saved subtitle_regex_filter equal to one of them is the untouched default
# and loads as the current one; any other value is the user's own and is kept
# (GUIConfigManager._refresh_cleanup_default). Owner ruling of 2026-11-13. When the
# default changes again, add the outgoing string here.
PREVIOUS_SUBTITLE_CLEANUP_DEFAULTS: frozenset[str] = frozenset(
    {
        "|".join(
            (
                r"\([^)]*\)|（[^）]*）",
                r"\[[^\]]*\]|［[^］]*］",
                r"[♪♬♫#～〜]+",
                r"^[^「『:：]+[:：]\s*",
                r"(?:^|(?<=[.!?…]\s))[-–—]\s+",
            )
        ),
        "|".join(
            (
                r"\([^)]*\)|（[^）]*）",
                r"\[[^\]]*\]|［[^］]*］",
                r"[♪♬♫#]+|(?<!\d)[～〜]+|[～〜]+(?!\d)",
                r"^[^「『:：\d]+[:：](?!\d)\s*",
                r"(?:^|(?<=[.!?…]\s))[-–—]\s+",
            )
        ),
    }
)

# Card media's ffmpeg pool (max_parallel_workers) defaults to one ffmpeg per CPU
# core, at most MEDIA_WORKERS_CAP; the old fixed six left most cores idle on
# bigger machines. Owner ruling of 2026-11-29. A saved value of exactly the old
# default 6 is the untouched default (no screen writes the field) and loads as
# the current one (GUIConfigManager._refresh_media_workers_default).
PREVIOUS_MEDIA_WORKERS_DEFAULT = 6
MEDIA_WORKERS_CAP = 12


def default_media_workers() -> int:
    """One ffmpeg per CPU core for card media, at most :data:`MEDIA_WORKERS_CAP`."""
    return min(os.cpu_count() or 1, MEDIA_WORKERS_CAP)


# Discrete whole-UI zoom presets (whole percents) offered in the Zoom dropdown
# (gui/widgets/panels/ui_settings_panel.py) and used to snap a folded legacy
# ui_font_scale value onto the nearest preset (GUIConfigManager._fold_removed_fields).
# All values sit inside the [1.0, 2.0] ui_zoom clamp range. Nothing below 100%:
# a QT_SCALE_FACTOR under 1 is outside what Qt renders, and a user at 75% got
# missing labels and fields and popups opening away from their controls.
# Qt-free so the config manager can import it without pulling in a widget module.
ZOOM_PRESETS: tuple[int, ...] = (100, 125, 150, 175, 200)


@dataclass(frozen=True)
class ChainEntry:
    """One entry in the dictionary lookup chain.

    Each entry references a folder under ~/.anki_miner/dicts/<dict_id>/.
    """

    kind: Literal["indexed"]
    dict_id: str | None = None
    enabled: bool = True


@dataclass(frozen=True)
class FreqEntry:
    """One enabled/ordered frequency source in the additive chain.

    References a folder under ~/.anki_miner/freqs/<source_id>/ holding an
    index.sqlite built by the frequency source importer. Sources are layered
    additively at lookup time (min rank wins for filtering/sorting; all hits
    are shown in the card breakdown).
    """

    source_id: str
    enabled: bool = True


@dataclass(frozen=True)
class PitchSourceEntry:
    """One enabled/ordered pitch accent source in the first-hit-wins chain.

    References a folder under ~/.anki_miner/pitch/<source_id>/ holding an
    index.sqlite built by the pitch source importer. Unlike the additive
    frequency chain, sources resolve first-hit-wins in chain order: the first
    enabled source whose lookup returns an entry wins, and later sources only
    fill words earlier sources miss.

    (Named PitchSourceEntry, not PitchEntry — that name is already the lookup
    record in services/pitch_accent_service.py.)
    """

    source_id: str
    enabled: bool = True


@dataclass(frozen=True)
class AudioSourceEntry:
    """One entry in the expression audio source chain.

    Pack entries reference a local audio pack under
    ~/.anki_miner/audio_packs/<pack_id>/.
    JPod101 entries are the always-available online fallback; pack_id is None.
    GoogleTTS entries are a synthetic Google Translate TTS online fallback;
    pack_id is None (like jpod101). ``edgetts`` entries are the synthetic
    Microsoft Edge read-aloud fallback (services/edge_tts_audio_fetcher.py);
    pack_id is None. The voice is the active profile's
    ``AudioDefaults.edge_voice``, so an entry for a language with no Edge
    voice builds nothing.

    ``custom`` / ``custom_json`` entries are user-configured URL-template sources
    (the local-audio-yomichan integration contract). ``url`` holds the template
    with ``{term}``/``{reading}``/``{language}`` placeholders; ``custom`` fetches
    the templated URL directly, ``custom_json`` fetches an ``audioSourceList``
    JSON document and downloads each listed URL in order. ``url`` is None for the
    non-custom kinds.
    """

    kind: Literal[
        "pack",
        "jpod101",
        "googletts",
        "custom",
        "custom_json",
        "edgetts",
        "wikimedia",
    ]
    pack_id: str | None = None
    url: str | None = None
    enabled: bool = True


def insert_above_first_enabled_fallback(
    chain: Sequence[AudioSourceEntry],
    new_entries: Sequence[AudioSourceEntry],
) -> tuple[AudioSourceEntry, ...]:
    """Splice *new_entries* above the first enabled always-available entry (else append).

    The chain is first-hit-wins, so anything the user adds — a pack or a custom
    URL source — must outrank the always-available fallback (jpod101, or the
    Google/Edge synthetic voice, which speaks every word) or it is never
    consulted for any word that fallback can serve. A disabled fallback is not
    an anchor: nothing needs to outrank it.
    """
    out = list(chain)
    insert_at = next(
        (
            index
            for index, entry in enumerate(out)
            if entry.kind in ("jpod101", "googletts", "edgetts") and entry.enabled
        ),
        len(out),
    )
    out[insert_at:insert_at] = new_entries
    return tuple(out)


def _valid_region(value: object) -> tuple[float, ...]:
    """Four frame fractions (x, y, w, h) inside the frame, rounded to 4 dp; anything else is ()."""
    if not isinstance(value, (tuple, list)) or len(value) != 4:
        return ()
    try:
        x, y, w, h = (round(float(v), 4) for v in value)
    except (TypeError, ValueError):
        return ()
    if not (0.0 <= x < 1.0 and 0.0 <= y < 1.0 and 0.0 < w <= 1.0 and 0.0 < h <= 1.0):
        return ()
    if x + w > 1.0001 or y + h > 1.0001:
        return ()
    return (x, y, w, h)


@dataclass(frozen=True)
class AnkiMinerConfig:
    """Immutable configuration for anki mining operations.

    All configuration is frozen (immutable) to ensure thread-safety
    and prevent accidental modifications during processing.
    """

    # Anki settings
    anki_deck_name: str = "Anki Miner"
    # Nothing chosen, as in every language: the setup wizard has the user pick.
    # A saved config keeps its own value (the whole config is written).
    anki_note_type: str = ""
    anki_fields: Mapping[str, str] = field(
        default_factory=lambda: {
            "word": "Expression",
            "sentence": "Sentence",
            "definition": "MainDefinition",
            "glossary": "",
            "picture": "Picture",
            "audio": "SentenceAudio",
            "expression_furigana": "ExpressionFurigana",
            "expression_reading": "",
            "sentence_furigana": "SentenceFurigana",
            "sentence_reading": "",
            "pitch_position": "",
            "pitch_category": "",
            # Inline pitch graph SVG / overline text (6.3). Both default ""
            # (feature off; wire byte-identical via the empty-name skip).
            "pitch_graph": "",
            "pitch_text": "",
            "frequency": "",
            "frequency_sort": "",
            "source": "",
            "expression_audio": "",
            # Secondary-language subtitle line for the sentence (F7). "" = off;
            # the mapped name is the switch, like sentence_reading.
            "sentence_translation": "",
            # The card's BCP-47 language tag (ja, zh-Hans, de), for a note type
            # that sets lang= by it. "" = off; the mapped name is the switch.
            "language": "",
        }
    )
    # JP Mining Note-style card-type marker. When card_type is non-empty, an "x"
    # is written into the matching field from card_type_marker_fields so the note
    # type renders the card as that type. "" = feature off (default; identical to
    # pre-feature behaviour). Kept OUT of anki_fields on purpose: verify_card_target
    # validates every non-empty anki_fields value, so storing all four marker names
    # there would force-validate fields a non-JPMN note type (e.g. Lapis) lacks.
    # Only the active marker is validated/written.
    card_type: Literal["", "word_and_sentence", "click", "sentence", "audio"] = ""
    card_type_marker_fields: Mapping[str, str] = field(
        default_factory=lambda: {
            "word_and_sentence": "IsWordAndSentenceCard",
            "click": "IsClickCard",
            "sentence": "IsSentenceCard",
            "audio": "IsAudioCard",
        }
    )
    ankiconnect_url: str = "http://127.0.0.1:8765"
    # Start Anki at launch when the startup check finds AnkiConnect unreachable
    # (gui/controllers/anki_auto_open.py). On by default (fresh installs; a saved
    # config keeps its value); a missing install or an offscreen session starts
    # nothing. Portable, not language-scoped: one preference for every mining
    # language.
    auto_open_anki: bool = True
    # AI-03: after a run that added at least one card, ask Anki to sync with
    # AnkiWeb once (AnkiConnect `sync`). A failed sync is a log warning, never a
    # failed run. Off by default, and off for a saved config that predates the
    # field (the dataclass default already says so). Portable, not
    # language-scoped.
    sync_anki_after_run: bool = False
    anki_tags: str = "auto-mined"  # Whitespace-separated tags applied to every mined card; empty string means no tags
    # Deck names excluded from known-words detection (Issue #38). Notes in these
    # decks (and their subdecks) are dropped from the findNotes query, so their
    # words are NOT treated as already-known. Empty tuple = scan the whole collection.
    excluded_decks: tuple[str, ...] = field(default_factory=tuple)
    # When True, a note whose cards are all suspended drops out of the same
    # findNotes query, so its word is mineable again and scores as unknown, like
    # a word in an excluded deck. Off by default (ruling C1: many users suspend
    # cards they already know), and off for a saved config that predates the
    # field. Portable, not language-scoped.
    ignore_suspended_cards: bool = False

    # Media extraction settings
    audio_padding: float = 0.3  # Seconds to add before/after subtitle timing
    screenshot_offset: float = 1.0  # Seconds after subtitle start for screenshot
    media_temp_folder: Path = field(default_factory=lambda: Path(tempfile.gettempdir()) / "anki_miner_temp")
    # Audio extraction settings (Issue #18)
    audio_format: str = "mp3"  # "mp3" | "opus"
    audio_bitrate: int = 96  # kbps, mono clips; applies to both mp3 and opus
    # F-02: loudness-normalise every sentence clip (single-pass loudnorm, plus a
    # 30 ms fade in and out); Condense runs the same filter on its output. On for
    # fresh installs. A saved config that predates the field loads it False
    # (GUIConfigManager._migrate_dict, keep_legacy_feature_switches), so an
    # existing user's clips stay byte-identical until they tick it. Portable,
    # not language-scoped.
    normalize_audio_loudness: bool = True

    # Audio Condenser settings. Persisted defaults for the Condense tab's inline
    # run options; the tab seeds its widgets from these on load and writes them
    # back on edit via config_changed → MainWindow.update_config (see
    # CondenseTab._on_option_changed). All plain scalars (auto-persist; no
    # __post_init__ coercion).
    condenser_padding_ms: int = 500  # Silence kept on each side of every dialogue line
    condenser_offset_ms: int = 0  # Shift every subtitle cue before condensing
    condenser_output_format: str = "mp3"  # "mp3" | "opus" | "flac"
    condenser_bitrate_kbps: int = 96  # kbps; mp3/opus only (flac ignores)
    condenser_filtered_chars: str = "♪♫♬♩〜～"  # Cues consisting only of these are dropped
    condenser_write_subtitles: bool = False  # Also write condensed .srt + .lrc sidecars
    condenser_tag_outputs: bool = False  # Show the pre-run metadata editor and tag outputs (Issue #113)
    condenser_merge_output: bool = False  # Folder mode: join the whole run into one file (F5)

    # Media Downloader settings (Utilities → Download). Persisted defaults for
    # the Download tab's inline run options, seeded/written back the same way as
    # condenser_* via config_changed → MainWindow.update_config. All plain
    # scalars (auto-persist; no __post_init__ coercion). The destination folder
    # is deliberately NOT config — it is session state (ui_state.ini), like the
    # other tool tabs' output folders.
    downloader_format_preset: str = "best"  # key into media_downloader's FORMAT_PRESETS or SUBTITLES_ONLY_PRESET
    downloader_custom_format: str = ""  # raw yt-dlp -f string; non-empty overrides the preset
    downloader_write_subtitles: bool = False  # --write-subs/--write-auto-subs (manual preferred)
    downloader_subtitle_langs: str = "ja"  # --sub-langs value
    downloader_audio_lang: str = ""  # preferred audio-track language; "" = best available
    downloader_embed_thumbnail: bool = False  # --embed-thumbnail
    downloader_embed_metadata: bool = False  # --embed-metadata

    # --- Manga OCR (Utilities → Manga OCR) ---
    # Persisted run option; unticked passes --force_cpu to mokuro. The tab's
    # "Redo already-processed volumes" box is deliberately NOT a field here
    # (overwrite-class options stay transient — test_overwrite_is_never_persisted).
    mokuro_use_gpu: bool = True

    # --- Video OCR (Utilities → Video OCR) ---
    # The subtitle region as fractions of the frame (x, y, w, h): a remembered run
    # option, () until the user draws one. Validated by name in __post_init__.
    video_ocr_region: tuple[float, ...] = ()

    # --- Inline run options remembered between launches --------------------
    # Set on a workflow screen rather than in Settings, and persisted the same
    # way condenser_*/downloader_* are: the screen folds its edit into a fresh
    # config and emits run_options_changed, which MainWindow.update_config
    # saves. Global, not language-scoped: each is the same decision in ja/zh/ko.
    review_words_before_mining: bool = False  # The word curator popup, all 7 mining screens
    youtube_align_captions: bool = False  # Align downloaded captions to the audio
    youtube_subtitle_source: str = "auto"  # "auto" | "transcribe" | "captions"
    deck_builder_mode: str = "all"  # DeckSelectionMode value: "all" | "top_n" | "coverage_pct"
    deck_builder_top_n: int = 1000
    deck_builder_coverage_pct: float = 90.0
    deck_builder_skip_known: bool = True  # "Skip words already in my Anki collection"
    # Ticked backfill group keys: card_backfiller.FIELD_GROUPS plus one per
    # profile-declared card field (measure_word, expression_pinyin, hanja, …).
    backfill_field_groups: tuple[str, ...] = ()

    # Animated screenshot settings (opt-in; static JPEG remains default)
    screenshot_animated: bool = False
    screenshot_animated_format: str = "avif"  # "avif" | "webp"
    screenshot_animated_clip_duration: float = 2.0  # seconds; capped by word.duration
    screenshot_animated_match_audio: bool = (
        False  # If True, clip spans full audio range (subtitle + audio_padding on both sides), overriding clip_duration
    )
    screenshot_animated_fps: int = 20
    screenshot_animated_height: int = 720  # scale-to-height, aspect preserved
    screenshot_animated_quality: int = 30  # 0-100 user scale, mapped per codec
    subtitle_offset: float = 0.0  # Seconds to shift subtitles (+ later, - earlier)

    # Secondary-language subtitle track (Video -> Single, F7). Off by default
    # and global (not language-scoped): the second file picker and its offset
    # appear on the tab only while this is on, so nothing new is on screen for
    # anyone who never asked. The track's offset is per run, never persisted
    # here -- like the subtitle offset spinbox, it is dialled per episode and
    # remembered with the recent file pair. Whether the translation reaches a
    # card is a separate switch: the "sentence_translation" anki_fields key.
    secondary_subtitle_enabled: bool = False

    # Word filtering settings
    allowed_pos: tuple[str, ...] = field(default_factory=lambda: ("名詞", "動詞", "形容詞", "副詞", "形状詞", "代名詞"))
    # NOTE: "非自立" here does NOT match unidic's "非自立可能" — and must not be
    # "fixed" to it. 非自立可能 is a LEXICAL tag attached to 出す/見る/いる in
    # every context (including as standalone main verbs), so excluding it would
    # drop legitimate independent verbs, not just compound fragments. Fragment
    # mining is solved by dictionary-attested compound matching instead
    # (services/compound_matcher.py).
    excluded_subtypes: tuple[str, ...] = field(
        default_factory=lambda: (
            "非自立",
            "数詞",
            "接尾",
            "助動詞",
            "接頭",
            "固有名詞",
        )
    )
    # Enabled name-wordset IDs (Issue #59). Each ID maps to a bundled
    # plain-text proper-noun list under resources/wordsets/<id>.txt.
    # Words on any enabled set are dropped from mining unless whitelisted.
    #
    # Default-ON (junk-reduction r3): all four bundled sets ship enabled so
    # proper nouns are dropped out of the box. The literal is a deliberate
    # duplicate of services.wordset_service.WORDSET_IDS — config must not
    # import services; a sync-assertion test (test_config_wordsets.py) pins
    # the two identical. Existing users are seeded once via the schema-v2
    # migration in gui/utils/config_manager.py.
    excluded_wordsets: tuple[str, ...] = field(
        default_factory=lambda: ("surnames", "given-names", "place-names", "org-product")
    )

    # Dictionary settings
    #
    # `dictionary_chain` is the runtime-authoritative list of providers in
    # priority order. `jmdict_path` is a still-live legacy field read by the
    # JMdict XML→SQLite setup flow (settings_tab.py and main_window.py) so
    # the UI knows where to find the user's XML and where to write the
    # indexed DB.
    dictionary_chain: tuple["ChainEntry", ...] = field(
        default_factory=lambda: (ChainEntry(kind="indexed", dict_id="jmdict-english", enabled=True),)
    )
    jmdict_path: Path = field(default_factory=lambda: ANKI_MINER_HOME / "JMdict_e")
    dicts_root: Path = field(default_factory=lambda: ANKI_MINER_HOME / "dicts")

    # Expression audio settings (Issue #73). Fetches word pronunciation audio
    # from an external endpoint and writes it to the expression_audio Anki field.
    # Activation mirrors other optional fields (frequency, pitch): the feature
    # is on iff anki_fields["expression_audio"] is non-empty. Off by default
    # because that field defaults to "".
    expression_audio_delay: float = 0.2  # Seconds between audio fetch requests.
    # Ordered list of audio sources tried in priority order.
    # The disabled googletts entry is present-but-off so the Settings UI can
    # list it; disabled => skipped in the factory => byte-for-byte pre-feature
    # behaviour (jpod101-only) is preserved exactly.
    expression_audio_chain: tuple["AudioSourceEntry", ...] = field(
        default_factory=lambda: (
            AudioSourceEntry(kind="jpod101"),
            AudioSourceEntry(kind="googletts", enabled=False),
        )
    )
    audio_packs_root: Path = field(default_factory=lambda: ANKI_MINER_HOME / "audio_packs")

    # Sentence TTS for reading sources (manga/novels), which have no source
    # audio. Reading-path only: video/YouTube/audiobook keep real ffmpeg clips.
    # The master flag is the sole opt-in switch — the target Anki field
    # (anki_fields["audio"]) is mapped by default, so field-presence gating
    # (the expression_audio pattern) cannot express consent here. Default OFF:
    # enabling sends full sentence text to Google/Naver and adds one network
    # round-trip per unique sentence, so it must be a deliberate choice.
    # Provider order is fixed (Google first, Papago fallback); the two bools
    # only select membership. Plain bools => no config migrator needed.
    reading_tts_enabled: bool = False
    reading_tts_google_enabled: bool = True
    reading_tts_papago_enabled: bool = True
    # F-11: crop a manga card's picture to the sentence's text blocks (their
    # union, padded 1.5x, clamped to the page; the full page when the unit has no
    # box). On for fresh installs. A saved config that predates the field loads
    # it False (keep_legacy_feature_switches). Portable, not language-scoped.
    crop_manga_to_text: bool = True

    # Pitch accent settings. Activation is resource-driven (see the pitch_active
    # property): the lookup runs iff at least one enabled source is in the
    # chain. There is no separate on/off flag — adding a source is the switch.
    #
    # DEPRECATED: pitch_accent_path is the legacy single-CSV location, kept only
    # as the source for the one-time legacy-pitch chain migration (and for
    # graceful downgrade to older app versions this release). Runtime lookups
    # never read it once the chain exists.
    pitch_accent_path: Path = field(default_factory=lambda: ANKI_MINER_HOME / "pitch_accent.csv")
    # First-hit-wins multi-source pitch chain. Each enabled PitchSourceEntry
    # references a per-source index under ~/.anki_miner/pitch/<source_id>/.
    # Empty by default; the boot-time legacy migration populates it from
    # pitch_accent.csv when present.
    pitch_chain: tuple["PitchSourceEntry", ...] = field(default_factory=tuple)
    pitch_root: Path = field(default_factory=lambda: ANKI_MINER_HOME / "pitch")
    # Set once the legacy pitch_accent.csv has been folded into the chain. An
    # explicit marker because the CSV is deliberately left on disk for
    # downgrade: inferring "already migrated" from a non-empty pitch_chain made
    # removing the migrated source re-import it on the next launch, undoing a
    # deletion the user was told could not be undone.
    legacy_pitch_migrated: bool = False
    # Output label format for the pitch_category Anki field.
    # "jp": 平板/頭高/中高/尾高/起伏 (legacy)
    # "romaji": heiban/atamadaka/nakadaka/odaka/kifuku (Yomitan/Lapis compatible)
    pitch_category_format: Literal["jp", "romaji"] = "jp"

    # Frequency settings
    # Activation is resource-driven (see the frequency_active property): the
    # frequency service loads iff at least one enabled source is in the chain.
    # There is no separate on/off flag — adding a source is the switch.
    #
    # The two ranks are the ends of ONE band. Lower rank = more common, so the
    # minimum drops the common end (words already known from sheer exposure) and
    # the maximum drops the rare end. 0 leaves that end open; both 0 = no filter.
    min_frequency_rank: int = 0  # 0 = no minimum; e.g. 500 = skip the top 500
    max_frequency_rank: int = 0  # 0 = no filtering; e.g. 10000 = only top 10k words
    # What happens to words carrying NO rank (missing from every loaded source).
    # False (default) is the Issue #34 rule: opting into a band means an unindexed
    # word cannot be shown to fall inside it, so it is dropped. True keeps them —
    # what a min-only band usually wants, since an unranked word is not shown to
    # be super-common either. Surfaced as a checkbox rather than inferred from
    # which end is set, because the honest answer differs per end.
    frequency_keep_unranked: bool = False

    # Additive multi-source frequency chain. Each enabled FreqEntry references a
    # per-source index under ~/.anki_miner/freqs/<source_id>/. Empty by default;
    # a later migration populates it from the legacy single-list config.
    frequency_chain: tuple["FreqEntry", ...] = field(default_factory=tuple)
    freqs_root: Path = field(default_factory=lambda: ANKI_MINER_HOME / "freqs")

    # Known word database
    known_words_db_path: Path = field(default_factory=lambda: ANKI_MINER_HOME / "known_words.db")
    use_known_words_db: bool = False
    # F-01: when True, Readability and the i+1 filter count a word as known only
    # once its Anki card has been reviewed at least once; mining exclusion and
    # Deck Filter keep using every card. Off by default, and off for a saved
    # config that predates the field (the dataclass default already says so).
    # Portable, not language-scoped.
    known_from_reviewed_cards: bool = False
    # When True (default), a word whose mined_form is written entirely in kana
    # also counts as known when its dictionary lemma is in the known set — so a
    # subtitle spelling うなずく doesn't re-mine an existing 頷く card. Kana-only
    # gated on purpose: kanji-variant homographs that unidic's lemma collapses
    # (殺る→遣る, Issue #19/#5) keep the exact mined_form match.
    known_words_match_kana_variants: bool = True
    # When True, the known-words subtraction in Phase 2 is skipped so ALL
    # mineable words are mined regardless of Anki collection state. Set by
    # the e2e harness's no-Anki/deterministic mode (tests/e2e/app_config.py).
    # Default False preserves the standard filter-against-known-vocab
    # behaviour.
    include_known_words: bool = False
    # When True, the per-episode reduction filters (frequency rank, word
    # lists, sentence dedup, cross-episode, i+1, sentence length) are
    # skipped. Known-words subtraction is unaffected (see
    # include_known_words). Set by the Android golden-contract fixtures
    # (scripts/engine_golden_contract_v2.py). Default False preserves normal
    # mining.
    bypass_optional_filters: bool = False
    # When True, notes are posted to AnkiConnect with
    # options={"allowDuplicate": True, "duplicateScope": "deck"} so words
    # already present elsewhere in the collection are still carded. Set by
    # both the Android golden-contract fixtures and the e2e harness's
    # no-Anki/deterministic mode. Default False preserves the standard
    # dedup behaviour.
    allow_duplicate_cards: bool = False

    # Script-type filters (Issue #57). When set, words whose card form
    # (mined_form) is written entirely in one kana script are dropped before
    # card creation. Useful for a kanji-focused deck / discarding katakana
    # loanwords. Both default False (no behaviour change). Gated by
    # bypass_optional_filters like the other optional reduction filters.
    exclude_hiragana_only_words: bool = False
    exclude_katakana_only_words: bool = False

    # Number + counter cards (3人 read よにん; services/number_counters.py). Off
    # by default: it mints one card per number, which most learners don't want.
    # Japanese only (Word Filters shows it under the kana filters); the parser
    # reads it, so it is in PARSE_RELEVANT_CONFIG_FIELDS.
    mine_number_counters: bool = False

    # Grammar point cards (んだ, でしょう, ください): the kana word list rows marked
    # "grammar" (services/kana_words.py), which LexicalJoiner skips when off. On
    # by default; some learners want words only. Japanese only (Word Filters
    # shows it under the kana filters); the parser reads it, so it is in
    # PARSE_RELEVANT_CONFIG_FIELDS.
    mine_grammar_points: bool = True

    # Interjection cards (えっと, ねえ, あっ, ははは): every interjection the
    # dictionary lists, standing alone in its line (SubtitleParserService.
    # _is_listed_interjection), and the kana word list rows marked
    # "interjection" (あのね, しまった). A stammer or a cry with no dictionary
    # entry is never mined. Off by default (owner): most learners do not want a
    # card for a gasp. Japanese only (Word Filters shows it under the kana
    # filters); the parser reads it, so it is in PARSE_RELEVANT_CONFIG_FIELDS.
    mine_interjections: bool = False

    # Person name cards (佐藤, 美咲, 山田太郎): a word the tagger tags as a
    # person's name, a place or firm name right before a name honorific (奈良
    # ちゃん), and a full name the matcher joined from name tokens
    # (SubtitleParserService._is_person_name). Off by default: a name is no card
    # even where the proper-noun settings mine proper nouns, as most learners
    # want no card for a character. A whitelisted name is mined either way.
    # Japanese only (Word Filters shows it under the kana filters); the parser
    # reads it, so it is in PARSE_RELEVANT_CONFIG_FIELDS.
    mine_person_names: bool = False

    # Cards for the words after a て-form that the verb's chain leaves out: やる,
    # いただく and くださる right after て (混ぜてやれ, 見ていただく), いい and
    # よい after て, ても and でも (渡ってもいい)
    # (SubtitleParserService._is_te_auxiliary_card). ている, てしまう and the
    # other shading auxiliaries are never cards. On by default: on the
    # benchmark it adds cards and no junk; some learners call them grammar.
    # Japanese only (Word Filters shows it under the kana filters); the parser
    # reads it, so it is in PARSE_RELEVANT_CONFIG_FIELDS.
    mine_te_auxiliaries: bool = True

    # Language-scoped display/content preferences (multi-language transition).
    # Deliberately generic rather than zh-prefixed: they are carried per
    # language by LANGUAGE_SCOPED_FIELDS, so ja/ko keep "" / False and zh gets
    # "simplified" / True from its profile's scoped_defaults.
    script_variant: str = ""  # "" | "simplified" | "traditional" | "br" | "pt"
    reading_tone_color: bool = False

    # Word list settings
    blacklist_path: Path | None = None
    whitelist_path: Path | None = None
    use_blacklist: bool = False
    use_whitelist: bool = False

    # Subtitle text filtering (Issue #8)
    # Python regex applied to each subtitle line after tag/HTML cleanup and
    # before tokenization. Matched text is replaced with subtitle_regex_replacement
    # (empty string = deletion). Both parse paths (raw entries for the viewer
    # and the mining path) honor the filter. On by default with the built-in
    # cleanup (fresh installs; a saved config keeps its value). These are ja's
    # values; every other profile sets its own in scoped_defaults.
    subtitle_regex_filter: str = DEFAULT_SUBTITLE_CLEANUP_PATTERN
    subtitle_regex_replacement: str = ""
    use_subtitle_regex_filter: bool = True
    # F-08: drop the cues that fall inside an opening or ending (named by the
    # video's chapter titles) before mining. On for fresh installs. A saved
    # config that predates the field loads it False
    # (keep_legacy_feature_switches). Portable, not language-scoped: the chapter
    # names it matches are the same in every mining language.
    skip_opening_ending: bool = True

    # Card formatting
    # When True, wrap the mined target word in <b>...</b> inside the
    # Sentence and SentenceFurigana fields. Match is the exact MeCab span
    # of the mined surface (after compound-merge), not a string search,
    # so duplicated surfaces in the same sentence bold only the morpheme
    # that was actually mined. See Issue #20. On by default (fresh installs;
    # a saved config keeps its value): a word with no tracked span falls back
    # to the plain sentence.
    bold_target_in_sentence: bool = True

    # Card styling (Issue #44). anki_miner emits definition HTML with its own
    # class scheme (`.yomitan-glossary`, `gloss-sc-*`, `data-sc-*`) and ships one
    # structural glossary stylesheet (resources/glossary.css). Glossary styling is
    # self-contained per card (the Yomitan model): a `<style>` block — that sheet
    # + the scoped styles.css of each dictionary in the field — is embedded as a
    # trailing block in each glossary/definition field at card-creation time
    # (`EpisodeProcessor._phase5_create` → `attach_card_style_block`). anki_miner
    # never writes to the note type's card styling.

    # Card creation order. When True, the words handed to phase 3 are re-sorted
    # into the order they first appear in the media, so the notes AnkiConnect
    # receives — and therefore Anki's new-card positions — follow the episode.
    # On by default (fresh installs; a saved config keeps its value). The sort
    # deliberately overrides three upstream orderings: the whitelist
    # force-include prepend, the Word Curator's clicked column sort, and the
    # season-mode merged pool order; turning it off keeps those.
    strict_card_order: bool = True

    # Deduplication settings. Keeps one card per example sentence: the FIRST
    # mineable word of a line wins and its sentence-mates are dropped. Off by
    # default because that keeper is positional, not pedagogical — a language
    # with an obligatory overt subject opens nearly every line on a pronoun, so
    # the line's real vocabulary is what gets traded away.
    deduplicate_sentences: bool = False
    # F-07: when a word occurs in several sentences, card the best-ranked one
    # instead of the first. On for fresh installs. A saved config that predates
    # the field loads it False (keep_legacy_feature_switches), so an existing
    # user's cards keep their sentence until they tick it. Portable, not
    # language-scoped.
    pick_best_sentence: bool = True

    # i+1 sentence filtering. When True, only mine words that have at least
    # one example sentence containing exactly one unknown lemma.
    # Supersedes deduplicate_sentences when enabled.
    use_i_plus_one_filter: bool = False
    # The N of the Sentence Rule's "up to i+N" (Issue #156): with
    # use_i_plus_one_filter on, a word is mined only from a sentence holding at
    # most this many unknown words, the word itself included. 1 is plain i+1,
    # so a config saved before the field loads as it did. Read only while
    # use_i_plus_one_filter is on; clamped to the combo's 1-3 in __post_init__.
    # Portable, not language-scoped, like use_i_plus_one_filter.
    sentence_rule_max_unknown: int = 1

    # Sentence length filter (Issue #33). Caps the example sentence by audio
    # duration and/or character count. Active whenever either cap is above 0
    # (each ``0``/``0.0`` means "no limit" for that dimension). Runs AFTER i+1
    # because filter_i_plus_one swaps each word's sentence/duration to its
    # chosen i+1 line — applying the cap before that swap would be silently
    # bypassed by the swap. The character cap is in LANGUAGE_SCOPED_FIELDS
    # (a character count depends on the script, so a cap tuned to Japanese
    # drops most German sentences); the duration cap stays global.
    max_sentence_duration_seconds: float = 0.0  # 0 = no duration cap
    max_sentence_chars: int = 0  # 0 = no character cap

    # Full-sentence mining (FUTURE_IDEAS 6). When True, a word whose subtitle
    # cue does not end a sentence is stamped with the neighbouring cues that
    # finish it, and the card carries the merged sentence, timings and clip
    # window instead of the fragment. The terminators come from the mining
    # language's profile (SentenceRules), which is why this is deliberately NOT
    # in LANGUAGE_SCOPED_FIELDS: the preference is the same decision in every
    # language, only the punctuation differs. Every subtitle-timed run inherits
    # it (video, YouTube, batch, audiobook — they all go through
    # process_episode); the reading sources have no cue timeline and ignore it.
    # The merged window is bounded by the clip strip's own ceiling
    # (services/cue_merge.py). Sentence dedup and the sentence-length caps
    # above are re-run over the merged sentence before curation: two words on
    # adjacent cues would otherwise both survive on one sentence, and a
    # fragment that passed the caps in phase 2 can grow past them.
    merge_incomplete_cues: bool = False

    # Reading tab: minimum times a word must occur in a single book/volume to be
    # mined. 1 = no minimum (filter off). Consumed via
    # WordFilterService.filter_by_episode_count, which early-returns when the
    # threshold is <= 1. Migration-safe: absent in old configs → backfilled to 1
    # by GUIConfigManager.load_config (unknown-key filter + dataclass default).
    reading_min_occurrence: int = 1

    # Update settings
    check_for_updates: bool = True
    skipped_update_version: str = ""
    last_known_version: str = ""

    # First-run flags (GUI-persisted; used to auto-create desktop shortcut once).
    # Fresh installs default False; GUIConfigManager seeds absent keys True only
    # when loading a pre-existing config.
    first_run_shortcut_done: bool = False
    # Set once the first-run recommended-resources setup has been offered (so the
    # Welcome dialog never re-fires). Persisted automatically; absent in old
    # configs is seeded True by GUIConfigManager.
    first_run_setup_done: bool = False

    # Performance settings
    # Number of parallel ffmpeg processes for card media (default_media_workers).
    max_parallel_workers: int = field(default_factory=default_media_workers)

    # Analytics settings
    stats_db_path: Path = field(default_factory=lambda: ANKI_MINER_HOME / "stats.db")

    # Logging
    log_path: Path = field(default_factory=lambda: ANKI_MINER_HOME / "anki_miner.log")

    # --- YouTube ---
    youtube_max_duration_s: int = 7200
    youtube_playlist_max: int = 100
    youtube_cookies_from_browser: str | None = None
    youtube_cookies_file: Path | None = None
    youtube_ffmpeg_location: Path | None = None
    # Optional explicit override for the yt-dlp executable. When unset,
    # anki_miner.utils.ytdlp_resolver prefers a verified app-managed copy
    # (~/.anki_miner/bin/), then PATH, then a bundled binary, then the bare literal.
    ytdlp_location: Path | None = None
    # When True, the GUI runs a throttled background yt-dlp self-update on startup
    # (auto-download to ~/.anki_miner/bin/, kept current). Independent of
    # check_for_updates (the app updater).
    #
    # Defaults ON, but only reaches genuinely fresh installs: GUIConfigManager
    # serializes every dataclass field, and this field predates
    # CONFIG_SCHEMA_VERSION 3, so every config file the app has ever written already
    # carries an explicit value that a load preserves. Existing users keep whatever
    # they had and are nudged instead, via the stale-binary validation warning, which
    # fires only while this is False.
    #
    # Default-ON is what keeps YouTube mining working: yt-dlp breaks whenever YouTube
    # changes something, and a bundled binary is pinned at build time. It is safe now
    # in a way it was not when P0 containment 048 forced it off — the download is
    # host-allowlisted, SHA-256 verified against the release manifest, atomically
    # installed, and receipt-gated before the resolver will select it.
    auto_update_ytdlp: bool = True
    # Install yt-dlp *nightly* builds (repo yt-dlp/yt-dlp-nightly-builds) instead
    # of stable when updating. Opt-in: nightlies are what fix YouTube breakage in
    # the days before a stable release (e.g. the 2026-08 android_vr kill,
    # yt-dlp#17456). Off does NOT uninstall an installed nightly — the managed
    # copy stays until a newer stable supersedes it (packaging.Version ordering).
    ytdlp_prerelease: bool = False
    # Once a week at startup, re-download every dictionary, frequency list and
    # pitch source whose saved index.json publishes a newer revision
    # (services/resource_updates.py). Each update rebuilds its slot in place,
    # so the chains keep their order and enabled state. Portable, not
    # language-scoped: one preference for every mining language.
    auto_update_dictionaries: bool = True

    # --- Bundled media tooling ---
    # Optional explicit overrides for the ffmpeg/ffprobe executables. When unset,
    # anki_miner.utils.ffmpeg_resolver falls back to a bundled binary (frozen
    # distributable) or the bare literal on PATH.
    ffmpeg_location: Path | None = None
    ffprobe_location: Path | None = None
    # Optional explicit override for the alass executable. When unset,
    # subtitle retiming falls back to alass on PATH.
    alass_location: Path | None = None
    # Optional explicit override for the mokuro executable. When unset,
    # anki_miner.utils.mokuro_resolver prefers the in-app uv environment under
    # uv_root, then mokuro on PATH.
    mokuro_location: Path | None = None

    # NOTE: the three alass alignment knobs (retime_split_penalty,
    # retime_correct_framerate, retime_single_offset) were removed when the
    # retime pipeline became self-tuning (engine chain + validation in
    # services/subtitle_retimer.py). The old `retime_single_offset=True`
    # default was the root cause of whole-season retime failures — a single
    # global shift cannot fix cross-release segmentation differences. Stale
    # persisted keys are ignored on load by GUIConfigManager.

    # ASR (Automatic Speech Recognition) settings. Used by the Local Subtitle
    # Creation feature (offline transcription via faster-whisper). Requires
    # the optional `[asr]` extra: pip install "anki-miner[asr]".
    # `asr_model` selects the faster-whisper model size. Unknown values are
    # silently reset to the default in __post_init__.
    # `asr_models_root` is the directory where downloaded model weights are
    # stored; derived from ANKI_MINER_HOME (never user-configurable directly).
    asr_model: str = "large-v3"
    # `asr_device` selects the transcription backend: "auto" = GPU (CUDA) if
    # usable else CPU; "cuda"/"cpu" force GPU/CPU. Unknown values reset to "auto".
    asr_device: str = "auto"
    asr_models_root: Path = field(default_factory=lambda: ANKI_MINER_HOME / "asr_models")
    # Managed directory for downloaded cuDNN/cuBLAS shared libs (preloaded before
    # a CUDA build); derived from ANKI_MINER_HOME, never user-configurable directly.
    cuda_libs_root: Path = field(default_factory=lambda: ANKI_MINER_HOME / "cuda_libs")
    # Managed directory for the in-app-downloaded onnxruntime pack that enables
    # Silero VAD (silence removal) in the bundle, where onnxruntime is stripped to
    # stay slim. Extracted onnxruntime/ tree is added to sys.path on demand.
    # Derived from ANKI_MINER_HOME, never user-configurable directly.
    onnx_pack_root: Path = field(default_factory=lambda: ANKI_MINER_HOME / "onnx_pack")
    # The two pinned meikiocr models for Utilities → Video OCR.
    # Derived from ANKI_MINER_HOME, never user-configurable directly.
    video_ocr_models_root: Path = field(default_factory=lambda: ANKI_MINER_HOME / "ocr_models")

    # Managed directory for in-app-downloaded executables (e.g. the alass
    # subtitle-alignment binary); derived from ANKI_MINER_HOME, never
    # user-configurable directly.
    bin_root: Path = field(default_factory=lambda: ANKI_MINER_HOME / "bin")

    # Root of the in-app uv installs (Utilities → Manga OCR's setup card):
    # uv_root/python (managed CPython), uv_root/mokuro (the venv). The uv
    # binary itself lives in bin_root beside alass.
    uv_root: Path = field(default_factory=lambda: ANKI_MINER_HOME / "uv")

    # Theme settings (UI state — persisted via gui_config.json).
    # `theme_favorites` is the curated list that drives the top-right combo;
    # the active `theme` does not need to be in favorites.
    theme: str = "light"
    theme_favorites: tuple[str, ...] = ("light", "dark")
    themes_root: Path = field(default_factory=lambda: ANKI_MINER_HOME / "themes")
    # Whole-UI zoom factor — the only interface-size control (a removed
    # ui_font_scale field used to be a second one; GUIConfigManager folds a
    # saved value into this on load). Injected as QT_SCALE_FACTOR before
    # QApplication is constructed (gui/app.py), so it scales everything
    # uniformly — fonts, spacing, fixed-size widgets, pixmaps. Restart-to-apply
    # (Qt reads QT_SCALE_FACTOR once at startup). Clamped to [1.0, 2.0] in
    # __post_init__ (see ZOOM_PRESETS for the floor).
    ui_zoom: float = 1.0
    # UI language code (BCP-47-ish short code, e.g. "en", "fr", "ru"). "en" is
    # the source language: no translator is installed for it. Persisted via
    # gui_config.json; applied at startup (restart-to-apply). Discussion #76.
    ui_language: str = "en"
    # Utilities tools the user took off the Utilities tab (Settings -> Utilities),
    # by stable sub-tab key (gui/capabilities.UTILITY_SUBTABS).
    # Hidden keys only, so a tool added in a later release shows by default.
    # Read through capabilities.effective_hidden_utilities: unknown keys are
    # ignored and a list naming every tool hides none. Global and portable:
    # not language-scoped, not machine-specific.
    # D18: a NEW install starts with Deck Filter and Download hidden (the tab
    # overflowed at 1024 px in five languages). An existing config file that
    # predates this field keeps every tool: GUIConfigManager's load path seeds
    # an absent key as empty (keep_legacy_utilities).
    hidden_utilities: tuple[str, ...] = ("deckfilter", "download")

    # Keyboard shortcut overrides (Settings -> Keyboard): action id ->
    # QKeySequence PortableText, "" = unbound. Overrides only: an action the
    # user never touched follows its code default (gui/utils/key_bindings.py),
    # so a changed default reaches existing users with no migration. Unknown ids
    # and unreadable sequences are ignored when resolved. Global and portable:
    # not language-scoped, not machine-specific.
    key_bindings: Mapping[str, str] = field(default_factory=dict)

    # Monotonic identity for committed GUI settings. Not user-editable.
    config_version: int = 0

    # Active MINING language (distinct from `ui_language`, the interface
    # language). "ja" is the pre-transition behaviour and the value every
    # existing config produces (absent key -> this default), so no
    # CONFIG_SCHEMA_VERSION bump is needed. Portable in settings exports (NOT in
    # machine_specific_fields): the language a user mines is a preference, the
    # resources backing it are the machine-local part.
    language: str = "ja"
    # Parked snapshots of the language-scoped settings for every language that is
    # NOT active; the active language's values always live in the normal fields.
    # Written and read only by languages/switching.py (Stage 1), so this stays
    # {} for single-language users. Deep-wrapped read-only below like anki_fields:
    # the config is shared across worker threads and a parked snapshot must not be
    # mutable in place.
    language_stash: Mapping[str, Mapping[str, object]] = field(default_factory=dict)

    def __post_init__(self):
        """Convert string paths to Path objects if needed.

        This is a frozen dataclass (frozen=True) for thread safety: config is
        shared across worker threads and must never be mutated in place (use
        ``dataclasses.replace()`` instead). Because the instance is frozen,
        normal attribute assignment raises, so coercion here goes through
        ``object.__setattr__``. That is intentional, not a workaround to be
        "cleaned up" — it is the supported way to normalise fields during
        __post_init__ on a frozen dataclass.
        """
        if (
            not isinstance(self.max_parallel_workers, int)
            or isinstance(self.max_parallel_workers, bool)
            or not 1 <= self.max_parallel_workers <= 20
        ):
            raise ValueError("max_parallel_workers must be an integer from 1 to 20")

        if self.script_variant not in _SCRIPT_VARIANT_IDS:
            raise ValueError("script_variant must be one of " + ", ".join(repr(v) for v in _SCRIPT_VARIANT_IDS))

        # Coerce by declared type; the four tables sit below the class. A JSON
        # round-trip yields str for a path and list for a tuple. Mappings are
        # wrapped read-only so the shared frozen config cannot be mutated in
        # place.
        for name in _PATH_FIELDS:
            value = getattr(self, name)
            if isinstance(value, str):
                object.__setattr__(self, name, Path(value))
        for name in _OPTIONAL_PATH_FIELDS:
            value = getattr(self, name)
            if isinstance(value, str):
                object.__setattr__(self, name, Path(value) if value else None)
        for name in _TUPLE_FIELDS:
            value = getattr(self, name)
            if isinstance(value, list):
                object.__setattr__(self, name, tuple(value))
        for name in _MAPPING_FIELDS:
            value = getattr(self, name)
            if not isinstance(value, types.MappingProxyType):
                object.__setattr__(self, name, types.MappingProxyType(dict(value)))
        if not isinstance(self.language_stash, types.MappingProxyType) or any(
            not isinstance(value, types.MappingProxyType) for value in self.language_stash.values()
        ):
            object.__setattr__(
                self,
                "language_stash",
                types.MappingProxyType(
                    {
                        # Keyed the same way `language` is normalized below, so a
                        # hand-edited " ZH" can still be matched against it.
                        str(code).strip().lower(): types.MappingProxyType(dict(values))
                        for code, values in dict(self.language_stash).items()
                    }
                ),
            )

        # Clamp ui_zoom to [1.0, 2.0]: a saved 75% opens at 100% (see ZOOM_PRESETS).
        object.__setattr__(self, "ui_zoom", max(1.0, min(2.0, float(self.ui_zoom))))
        object.__setattr__(self, "video_ocr_region", _valid_region(self.video_ocr_region))

        # Clamp the Deck Builder run options to their spinbox ranges. A config
        # value outside them would otherwise be silently re-clamped by the
        # widget at seed time, so the saved value and the shown value would
        # disagree.
        object.__setattr__(self, "deck_builder_top_n", max(1, min(100_000, int(self.deck_builder_top_n))))
        object.__setattr__(
            self, "deck_builder_coverage_pct", max(1.0, min(100.0, float(self.deck_builder_coverage_pct)))
        )
        # The same for the Sentence Rule's i+N (Issue #156): the combo offers
        # i+1 to i+3, and a 0 would make the filter drop every word.
        object.__setattr__(self, "sentence_rule_max_unknown", max(1, min(3, int(self.sentence_rule_max_unknown))))

        # Two loops so the ui_language line keeps its place between the
        # run-option resets and the ASR resets (today's evaluation order).
        for name in ("deck_builder_mode", "youtube_subtitle_source"):
            allowed, default = _ENUM_RESETS[name]
            if getattr(self, name) not in allowed:
                object.__setattr__(self, name, default)

        # Normalize ui_language: lower-case, strip, empty → "en". Lenient (no
        # whitelist) so a contributor's freshly-added language code is accepted
        # before its catalog is fully wired; install_translators no-ops on a
        # code with no .qm.
        object.__setattr__(self, "ui_language", str(self.ui_language).strip().lower() or "en")

        for name in ("asr_model", "asr_device"):
            allowed, default = _ENUM_RESETS[name]
            if getattr(self, name) not in allowed:
                object.__setattr__(self, name, default)

        # Normalize and validate the mining language. An unknown or hand-edited
        # value resets to "ja" rather than raising, matching asr_model/asr_device:
        # a config written by a newer build must still load on an older one.
        code = str(self.language).strip().lower()
        object.__setattr__(self, "language", code if code in _LANGUAGE_CODES else "ja")

    @property
    def frequency_active(self) -> bool:
        """Whether frequency data should load — iff an enabled source is configured.

        Replaces the removed ``use_frequency_data`` flag. This gates index load,
        the max-frequency-rank mining filter, the rank shown in the curation
        preview, and the CSV-export rank column — all of which happen *before*
        the card write, so a mapped ``frequency`` Anki field is the wrong signal
        (that only controls whether the rank is written onto the card). The
        default chain is empty, so default configs are inactive (byte-identical).
        Note: a truthy value means the service *should* load; it still yields no
        provider if the enabled source lacks a valid on-disk index.
        """
        return any(e.enabled for e in self.frequency_chain)

    @property
    def pitch_active(self) -> bool:
        """Whether pitch lookup should load — iff an enabled source is configured.

        Replaces the removed ``use_pitch_accent`` flag (and, since the
        multi-source chain, the legacy file-presence check on
        ``pitch_accent_path``). Like frequency, this drives pre-card-write
        surfaces (CSV export), so the chain — not a mapped pitch field — is the
        switch. The default chain is empty, so default configs are inactive;
        the boot-time legacy migration back-fills it for existing CSV users.
        """
        return any(e.enabled for e in self.pitch_chain)


def _fields_annotated(annotation: object) -> tuple[str, ...]:
    """Names of the AnkiMinerConfig fields declared exactly ``annotation``, in declaration order."""
    return tuple(f.name for f in fields(AnkiMinerConfig) if f.type == annotation)


# __post_init__'s coercion tables, derived from the annotations so a new field
# of one of these types is coerced with nothing to register.
_PATH_FIELDS = _fields_annotated(Path)
_OPTIONAL_PATH_FIELDS = _fields_annotated(Path | None)
_TUPLE_FIELDS = _fields_annotated(tuple[str, ...])
_MAPPING_FIELDS = _fields_annotated(Mapping[str, str])
