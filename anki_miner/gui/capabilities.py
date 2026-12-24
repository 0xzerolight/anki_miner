"""Curated catalogue of user-facing features for the Usage Guide browser.

This registry exists to answer the single most common support question —
*"Can it do X?"* — for features that already exist but are buried among the
~100 settings and several feature tabs. Each :class:`Capability` is a hand-written
entry (NOT introspected from config) because the value here is good phrasing and
search synonyms, which an auto-generated list cannot provide.

MAINTENANCE CONVENTION: when you add a user-facing feature or setting, add a
``Capability`` entry here so it shows up in the Usage Guide (menu-bar button, F1).
A test (``tests/unit/test_capabilities.py``) checks that every ``target`` resolves
to a real tab/sub-tab, but nothing forces coverage of new settings -- that is on
you. Menu/dialog-only features omit ``target`` (no Open button); their
description must say where they live. An entry for a setting a language gate
hides carries that same capability in ``requires``, so the guide never sends a
user to a row their mining language does not show.

User-visible strings (``title``, ``description``, ``category``) are wrapped in
``QT_TRANSLATE_NOOP`` so ``pylupdate`` extracts them under the ``Capabilities``
context; they hold the English source verbatim and are localised at display time
via ``QCoreApplication.translate(TRANSLATION_CONTEXT, text)``. ``keywords`` stay
untranslated on purpose -- they preserve English/romaji jargon users type (like
"i+1", "tts", "ocr") alongside the translated title and description.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from PyQt6.QtCore import QT_TRANSLATE_NOOP, QCoreApplication

TRANSLATION_CONTEXT = "Capabilities"

# Stable main-tab keys in tab-bar order: app.compose_main_window registers the
# tabs in this order and MainWindow._MAIN_TAB_CLASSES lists them the same way.
# The default Ctrl+1..6 bindings follow it (gui/utils/key_bindings.py).
MAIN_TAB_ORDER: tuple[str, ...] = (
    "video",
    "audiobook",
    "reading",
    "analytics",
    "subtitles",
    "settings",
)
# Stable main-tab keys (resolved by MainWindow._main_tab_index, never indices).
MAIN_TABS: frozenset[str] = frozenset(MAIN_TAB_ORDER)
# Stable settings sub-tab keys (resolved by SettingsTab.open_subtab).
SETTINGS_SUBTABS: frozenset[str] = frozenset(
    {
        "anki",
        "media",
        "dictionaries",
        "audio",
        "frequency",
        "pitch",
        "mining_language",
        "filtering",
        "sentences",
        "youtube",
        "subtitles",
        "ui",
        "utilities",
        "keyboard",
    }
)
# The Utilities tab's tools, in tab-bar order. SubtitlesTab builds its inner
# tabs in this order and Settings -> Utilities shows one checkbox per key, so
# this tuple and SUBTAB_KEYS["subtitles"] are the same set.
UTILITY_SUBTABS: tuple[str, ...] = (
    "generate",
    "retime",
    "condense",
    "backfill",
    "deckfilter",
    "download",
    "mokuro",
    "booksync",
    "readability",
    "tracks",
    "videoocr",
    "volume",
)
# Valid sub-tab keys per container main tab (resolved by the container's
# duck-typed ``open_subtab``). Main tabs absent here have no sub-tabs.
SUBTAB_KEYS: dict[str, frozenset[str]] = {
    "settings": SETTINGS_SUBTABS,
    "video": frozenset({"single", "batch", "youtube", "deckbuilder"}),
    "reading": frozenset({"manga", "novels", "subtitles", "text", "deck"}),
    "subtitles": frozenset(UTILITY_SUBTABS),
}


def utility_labels() -> dict[str, str]:
    """Each Utilities tool's translated tab label, keyed, in tab-bar order.

    One table for the tab bar and the Settings checkboxes, so the two always
    name a tool the same way. The strings keep the ``MainWindow`` context they
    have always had, and each stays a literal ``translate`` call: pylupdate
    reads the source, so a label built any other way is never extracted.
    """
    return {
        "generate": QCoreApplication.translate("MainWindow", "Generate"),
        "retime": QCoreApplication.translate("MainWindow", "Retime"),
        "condense": QCoreApplication.translate("MainWindow", "Condense"),
        "backfill": QCoreApplication.translate("MainWindow", "Card Backfill"),
        "deckfilter": QCoreApplication.translate("MainWindow", "Deck Filter"),
        "download": QCoreApplication.translate("MainWindow", "Download"),
        "mokuro": QCoreApplication.translate("MainWindow", "Manga OCR"),
        "booksync": QCoreApplication.translate("MainWindow", "Audiobook Sync"),
        "readability": QCoreApplication.translate("MainWindow", "Readability"),
        "tracks": QCoreApplication.translate("MainWindow", "Tracks"),
        "videoocr": QCoreApplication.translate("MainWindow", "Video OCR"),
        "volume": QCoreApplication.translate("MainWindow", "Volume"),
    }


def effective_hidden_utilities(stored: Iterable[str]) -> frozenset[str]:
    """The Utilities tools to leave off the tab, from ``config.hidden_utilities``.

    Keys no tool answers to (a hand edit, a tool from another version) are
    dropped. A stored list naming every tool hides none: the tab always shows
    at least one tool, and Settings will not uncheck the last box, so only a
    hand-edited file gets here.
    """
    hidden = frozenset(stored) & frozenset(UTILITY_SUBTABS)
    return frozenset() if len(hidden) == len(UTILITY_SUBTABS) else hidden


#: Tool key -> the profile capability it needs (E17). A language without it hides the tool.
_GATED_TOOLS: dict[str, str] = {"mokuro": "manga_ocr", "videoocr": "video_ocr"}


def language_gated_utilities(capabilities: frozenset[str]) -> frozenset[str]:
    """The Utilities tools a mining language with ``capabilities`` cannot use (E17: Manga OCR and Video OCR need an engine that reads it)."""
    return frozenset(key for key, needed in _GATED_TOOLS.items() if needed not in capabilities)


def hidden_utilities_on_tab(stored: Iterable[str], capabilities: frozenset[str]) -> frozenset[str]:
    """The tools the Utilities tab leaves off: the user's hidden ones plus the language-gated ones.

    ``stored`` is ``config.hidden_utilities``, read through
    :func:`effective_hidden_utilities`. If the two together would hide every
    tool, only the language gate applies, so the tab always shows a tool.
    Settings → Utilities reads the same rule, so its boxes say what the tab shows.
    """
    gated = language_gated_utilities(capabilities)
    hidden = effective_hidden_utilities(stored) | gated
    return gated if hidden >= frozenset(UTILITY_SUBTABS) else hidden


# Display categories (deduped; translated at display time).
_CAT_WORKFLOWS = QT_TRANSLATE_NOOP("Capabilities", "Mining workflows")
_CAT_FILTERING = QT_TRANSLATE_NOOP("Capabilities", "Filtering: what gets mined")
_CAT_SOURCES = QT_TRANSLATE_NOOP("Capabilities", "Dictionaries, frequency & pitch")
_CAT_AUDIO = QT_TRANSLATE_NOOP("Capabilities", "Audio")
_CAT_MEDIA = QT_TRANSLATE_NOOP("Capabilities", "Media: clips & screenshots")
_CAT_CARDS = QT_TRANSLATE_NOOP("Capabilities", "Anki cards")
_CAT_APPEARANCE = QT_TRANSLATE_NOOP("Capabilities", "Appearance & language")
_CAT_TOOLS = QT_TRANSLATE_NOOP("Capabilities", "Tools & maintenance")


@dataclass(frozen=True)
class CapabilityTarget:
    """Where a capability lives, by stable key (never a hard-coded tab index).

    ``main_tab`` is one of :data:`MAIN_TABS`. ``subtab`` optionally names an
    inner sub-tab of a container main tab; valid keys per container are in
    :data:`SUBTAB_KEYS` and are resolved by the container widget's duck-typed
    ``open_subtab``. It MUST stay the second positional field — the catalogue
    constructs targets positionally.
    """

    main_tab: str
    subtab: str | None = None


@dataclass(frozen=True)
class Capability:
    """One searchable feature entry shown in the Usage Guide browser."""

    id: str
    title: str
    description: str
    category: str
    # None marks a menu/dialog-only feature: it is listed and searchable but
    # offers no "Open" button, so its description must say where it lives.
    target: CapabilityTarget | None = None
    keywords: tuple[str, ...] = field(default_factory=tuple)
    # A profile capability name (languages/profile.py) the active mining
    # language must declare for this entry to be listed -- the same flag that
    # gates the setting the entry describes, never a new one. "" lists the
    # entry for every language, which is what an entry describing a
    # language-independent feature wants.
    requires: str = ""


CAPABILITIES: tuple[Capability, ...] = (
    # --- Mining workflows (whole feature tabs) -----------------------------
    Capability(
        id="episode-mining",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mine a single episode"),
        description=QT_TRANSLATE_NOOP("Capabilities", "Mine vocabulary from one video paired with its subtitle file."),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("video", "single"),
        keywords=("single", "episode", "movie", "film", "video", "one file"),
    ),
    Capability(
        id="batch-mining",
        title=QT_TRANSLATE_NOOP("Capabilities", "Batch-mine a whole folder"),
        description=QT_TRANSLATE_NOOP("Capabilities", "Queue an entire folder of episodes and mine them in one run."),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("video", "batch"),
        keywords=("batch", "folder", "bulk", "season", "multiple", "queue", "many episodes"),
    ),
    Capability(
        id="multi-series-queue",
        title=QT_TRANSLATE_NOOP("Capabilities", "Queue several series at once"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Add multiple series to one batch run, each with its own video and subtitle folders and per-series subtitle offset.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("video", "batch"),
        keywords=("multiple series", "several shows", "per-series offset", "queue series", "different folders"),
    ),
    Capability(
        id="word-curator",
        title=QT_TRANSLATE_NOOP("Capabilities", "Review words before mining"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Approve or reject each word, pick its sentence and scene, trim its audio, mark words known, and fix a mistranscribed sentence or swap the word to mine -- before any card is created. "
            "When a word has entries in several dictionaries, choose which one the card's Definition uses.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("video", "batch"),
        keywords=(
            "curator",
            "review",
            "approve",
            "confirm",
            "pick words",
            "preview cards",
            "trim audio",
            "curation",
            "edit sentence",
            "fix transcription",
            "wrong word",
            "ocr error",
            "dictionary",
        ),
    ),
    Capability(
        id="secondary-subtitles",
        title=QT_TRANSLATE_NOOP("Capabilities", "Secondary-language subtitles"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Load a second subtitle file in your own language beside the mining-language one: it shows under "
            "the line in the Word Curator preview and can be saved to a Translation field. "
            "Leave the file empty and Anki Miner picks a translation itself: a subtitle named for the video, "
            "or a text track inside it, in your interface language or else English. The Activity Log names "
            "the track it used. "
            "On Video → Batch, point it at a folder of translation subtitles instead and they pair to the "
            "videos by episode number. Turn it on under Settings → Sentences.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("video", "single"),
        keywords=(
            "translation",
            "bilingual",
            "english subtitles",
            "second subtitle",
            "secondary",
            "dual subtitles",
            "batch",
            "folder",
            "auto pick",
            "embedded track",
        ),
    ),
    Capability(
        id="deck-builder",
        title=QT_TRANSLATE_NOOP("Capabilities", "Build a deck by coverage %"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Build a frequency-ordered deck that covers a chosen percentage of a whole corpus. Preview creates "
            "the deck in Anki if it doesn't exist yet; the preview numbers are approximate -- a word whose card "
            "form another dictionary form already took can show as already known.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("video", "deckbuilder"),
        keywords=("deck builder", "corpus", "coverage", "frequency deck", "premade", "premine", "top words"),
    ),
    Capability(
        id="deck-builder-modes",
        title=QT_TRANSLATE_NOOP("Capabilities", "Deck Builder modes (all / top N / coverage %)"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Deck Builder always skips per-episode filters and checks for duplicates only in the deck it builds; "
            "pick every word, the top N, or a coverage target, and optionally skip known words.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("video", "deckbuilder"),
        keywords=(
            "bypass filters",
            "include known",
            "allow duplicates",
            "complete deck",
            "top n",
            "coverage target",
            "everything",
        ),
    ),
    Capability(
        id="youtube-mining",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mine from YouTube"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Mine straight from a YouTube or Bilibili link or playlist -- no local files needed."
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("video", "youtube"),
        keywords=("youtube", "bilibili", "url", "playlist", "online", "stream", "web video"),
    ),
    Capability(
        id="audiobook-mining",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mine from an audiobook"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Mine vocabulary from an audiobook or audio file using its transcript."
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("audiobook"),
        keywords=("audiobook", "audio", "mp3", "book", "listening", "ln"),
    ),
    Capability(
        id="lrc-lyrics",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mine songs from .lrc lyrics"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Use a .lrc lyrics file wherever a subtitle file goes. Each line lasts until the next one starts. "
            "Pair a song with its lyrics on Audiobooks, condense it in Condense, or mine a music video on Video.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("audiobook"),
        keywords=("lrc", "lyrics", "song", "music", "karaoke", "synced lyrics"),
    ),
    Capability(
        id="manga-mining",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mine from manga"),
        description=QT_TRANSLATE_NOOP("Capabilities", "Mine vocabulary from manga volumes processed with mokuro."),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("reading", "manga"),
        keywords=("manga", "mokuro", "reading", "cbz", "comic"),
    ),
    Capability(
        id="novels-mining",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mine from novels"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Mine vocabulary from novels and other text (EPUB, PDF, Aozora, plain text)."
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("reading", "novels"),
        keywords=("novel", "epub", "text", "book", "reading", "aozora", "ln", "light novel", "pdf"),
    ),
    Capability(
        id="epub-author-furigana",
        title=QT_TRANSLATE_NOOP("Capabilities", "Readings from a book's own furigana"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "When a Japanese EPUB prints furigana over a word, the card takes that reading instead of the "
            "parser's guess.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("reading", "novels"),
        keywords=("furigana", "ruby", "reading", "epub", "name", "author"),
        requires="furigana",
    ),
    Capability(
        id="text-mining",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mine pasted text or a web article"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Paste text in your mining language, or fetch a web article by its address, and mine it into Anki "
            "cards. A fetched article's cards name the page and site as their source.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("reading", "text"),
        keywords=(
            "paste",
            "text",
            "clipboard",
            "copy paste",
            "raw text",
            "snippet",
            "article",
            "web",
            "url",
            "website",
            "fetch",
            "news",
            "blog",
        ),
    ),
    Capability(
        id="subtitle-file-mining",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mine subtitle files without video"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Mine vocabulary straight from subtitle files (.srt/.ass/.vtt) as text -- no video needed.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("reading", "subtitles"),
        keywords=("subtitle only", "srt", "ass", "vtt", "no video", "script", "transcript"),
    ),
    Capability(
        id="anki-deck-mining",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mine an existing Anki deck"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Mine the sentences of a deck already in Anki, such as a subs2srs, movies2anki or "
            "asbplayer deck, as if they were subtitle lines. New cards reuse each card's audio "
            "and picture; the source deck is not changed.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("reading", "deck"),
        keywords=(
            "subs2srs",
            "movies2anki",
            "asbplayer",
            "sentence deck",
            "sentence cards",
            "premade deck",
            "shared deck",
            "anki deck",
            "morphman",
            "ankimorphs",
        ),
    ),
    Capability(
        id="subtitle-generate",
        title=QT_TRANSLATE_NOOP("Capabilities", "Generate subtitles from audio"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Create subtitles from audio with a local Whisper model -- as a standalone tool. Long lines are split "
            "at sentence ends, and a second run on the same file reuses the saved transcript.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("subtitles", "generate"),
        keywords=("generate subtitles", "asr", "whisper", "transcribe", "standalone"),
    ),
    Capability(
        id="subtitle-retime",
        title=QT_TRANSLATE_NOOP("Capabilities", "Re-time existing subtitles"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Re-sync existing subtitles against the video -- as a standalone tool."
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("subtitles", "retime"),
        keywords=("retime", "resync", "re-time", "alass", "sync subtitles", "offset", "standalone"),
    ),
    Capability(
        id="retime-workbench",
        title=QT_TRANSLATE_NOOP("Capabilities", "Fine-tune subtitle timing by ear"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Pick a line, nudge the offset with the arrow keys, and instantly hear it to check the sync against the video.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("subtitles", "retime"),
        keywords=("nudge", "manual sync", "by ear", "listen", "a/b compare", "offset preview"),
    ),
    Capability(
        id="subtitle-condense",
        title=QT_TRANSLATE_NOOP("Capabilities", "Condense audio from subtitles"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Build dialogue-only condensed audio from a video or audio file and its subtitles."
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("subtitles", "condense"),
        keywords=("condense", "condensed audio", "dialogue only", "immersion", "passive listening", "standalone"),
    ),
    Capability(
        id="deck-filter",
        title=QT_TRANSLATE_NOOP("Capabilities", "Filter a premade deck into a new deck"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Copy the notes of a premade Anki deck that survive your filters — known words, "
            "frequency band, blacklist, script type (Japanese, Korean) — into a new deck. The source deck is not "
            "modified.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("subtitles", "deckfilter"),
        keywords=(
            "deck filter",
            "premade deck",
            "shared deck",
            "core deck",
            "filter deck",
            "copy notes",
            "known words",
            "morphman",
        ),
    ),
    Capability(
        id="condense-options",
        title=QT_TRANSLATE_NOOP("Capabilities", "Condense: track pickers & extra outputs"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Pick the audio and subtitle tracks to condense, and also write condensed subtitles (.srt) and lyrics (.lrc).",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("subtitles", "condense"),
        keywords=(
            "audio track",
            "subtitle track",
            "lrc",
            "lyrics",
            "condensed subtitles",
            "track selection",
            "merge",
            "season",
            "one file",
            "single file",
        ),
    ),
    Capability(
        id="condense-metadata",
        title=QT_TRANSLATE_NOOP("Capabilities", "Tag condensed audio with metadata"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Optionally add title, album, artist and cover art to condensed audio outputs before the run.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("subtitles", "condense"),
        keywords=("metadata", "id3", "tags", "album", "artist", "cover art", "mp3 tags"),
    ),
    Capability(
        id="analytics",
        title=QT_TRANSLATE_NOOP("Capabilities", "View mining history & stats"),
        description=QT_TRANSLATE_NOOP("Capabilities", "See what you've mined over time with history and statistics."),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("analytics"),
        keywords=("analytics", "stats", "statistics", "history", "progress", "count", "graph"),
    ),
    Capability(
        id="analytics-history",
        title=QT_TRANSLATE_NOOP("Capabilities", "Browse your whole mining history"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Analytics lists every run you have mined. Pick a period, group the runs by day, week or month, see "
            "the cards per period in a chart, and export the table as a CSV file.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("analytics"),
        keywords=("history", "chart", "csv", "export history", "cards per day", "per week", "per month", "trend"),
    ),
    Capability(
        id="analytics-run-undo",
        title=QT_TRANSLATE_NOOP("Capabilities", "Show or delete a past run's cards"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Select a run in Analytics → Mining History to open its cards in Anki's browser or to delete them. "
            "The confirmation says how many of its cards are still in Anki and how many you have reviewed. Runs "
            "mined before this version have no card list.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("analytics"),
        keywords=(
            "undo run",
            "delete run",
            "delete cards",
            "show in anki",
            "browse cards",
            "remove mined cards",
            "past run",
        ),
    ),
    Capability(
        id="analytics-known-words",
        title=QT_TRANSLATE_NOOP("Capabilities", "Track how many words you know"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "The Known Words card on Analytics counts the words Anki Miner treats as known in the current mining "
            "language and shows how that number changed. It is counted while Anki is running, at most once every "
            "ten minutes.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("analytics"),
        keywords=("known words", "vocabulary size", "word count", "growth", "progress"),
    ),
    Capability(
        id="analytics-frequency-coverage",
        title=QT_TRANSLATE_NOOP("Capabilities", "See how much of a frequency list you know"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Analytics → Frequency Coverage counts the words you know in ranks 1–1,000 up to 20,000 of your "
            "first frequency list with numeric ranks, and lists the missing words of each band. It needs Anki "
            "running.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("analytics"),
        keywords=("coverage", "frequency list", "rank band", "missing words", "top 1000", "top 10000"),
    ),
    Capability(
        id="reset-stats",
        title=QT_TRANSLATE_NOOP("Capabilities", "Reset mining statistics"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Clear every recorded session and difficulty score to start counting again."
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("analytics"),
        keywords=("reset stats", "clear statistics", "wipe analytics", "erase history", "start over", "delete stats"),
    ),
    Capability(
        id="youtube-cookies",
        title=QT_TRANSLATE_NOOP("Capabilities", "YouTube cookies / bot bypass"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Use your browser cookies to get past YouTube sign-in and bot checks."
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("settings", "youtube"),
        keywords=("cookies", "bot", "sign in", "age restricted", "login", "403", "verify"),
    ),
    Capability(
        id="youtube-limits",
        title=QT_TRANSLATE_NOOP("Capabilities", "YouTube duration & playlist limits"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Cap the maximum video duration and how many playlist videos are fetched."
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("settings", "youtube"),
        keywords=("playlist limit", "max videos", "duration", "length cap", "too long"),
    ),
    Capability(
        id="youtube-align-captions",
        title=QT_TRANSLATE_NOOP("Capabilities", "Align YouTube captions to the audio"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Retime YouTube's own captions against the video's audio before mining."
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("settings", "youtube"),
        keywords=("align captions", "caption timing", "subtitle timing", "out of sync", "retime"),
    ),
    Capability(
        id="ytdlp-maintenance",
        title=QT_TRANSLATE_NOOP("Capabilities", "Keep yt-dlp up to date"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Keep the yt-dlp downloader up to date, or update it on demand.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("settings", "youtube"),
        keywords=("yt-dlp", "ytdlp", "update downloader", "youtube broken"),
    ),
    Capability(
        id="mining-language",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mine another language"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Switch the language you mine; each keeps its own dictionaries, filters, deck and card fields. "
            "Most languages download their engine here the first time.",
        ),
        category=_CAT_WORKFLOWS,
        target=CapabilityTarget("settings", "mining_language"),
        keywords=(
            "language",
            "japanese",
            "日本語",
            "korean",
            "한국어",
            "chinese",
            "mandarin",
            "中文",
            "english",
            "catalan",
            "català",
            "german",
            "deutsch",
            "portuguese",
            "português",
            "brazilian",
            "french",
            "français",
            "spanish",
            "español",
            "italian",
            "italiano",
            "dutch",
            "nederlands",
            "norwegian",
            "norsk bokmål",
            "bokmål",
            "romanian",
            "română",
            "greek",
            "ελληνικά",
            "finnish",
            "suomi",
            "hungarian",
            "magyar",
            "croatian",
            "hrvatski",
            "swedish",
            "svenska",
            "polish",
            "polski",
            "lithuanian",
            "lietuvių",
            "danish",
            "dansk",
            "turkish",
            "türkçe",
            "indonesian",
            "bahasa indonesia",
            "russian",
            "русский",
            "arabic",
            "\u0627\u0644\u0639\u0631\u0628\u064a\u0629",
            "thai",
            "ไทย",
            "persian",
            "farsi",
            "فارسی",
            "slovenian",
            "slovenščina",
            "ukrainian",
            "українська",
            "vietnamese",
            "tiếng việt",
            "cantonese",
            "粵語",
            "廣東話",
            "jyutping",
            "hebrew",
            "עברית",
            "niqqud",
            "rtl",
            "hangul",
            "switch language",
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
        ),
    ),
    # --- Filtering ---------------------------------------------------------
    Capability(
        id="i-plus-one",
        title=QT_TRANSLATE_NOOP("Capabilities", "i+1 sentence mining"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Mine only sentences that contain exactly one unknown word, or up to two or three (i+2, i+3).",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "sentences"),
        keywords=(
            "i+1",
            "i+2",
            "i+3",
            "n+1",
            "n+2",
            "n+3",
            "1t",
            "one unknown",
            "single unknown",
            "two unknown",
            "three unknown",
            "comprehensible input",
        ),
    ),
    Capability(
        id="frequency-rank-filter",
        title=QT_TRANSLATE_NOOP("Capabilities", "Keep words inside a frequency band"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Skip words rarer than a maximum rank, more common than a minimum rank, or missing from your frequency lists.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=(
            "max rank",
            "min rank",
            "frequency cutoff",
            "range",
            "band",
            "too common",
            "too rare",
            "unranked",
            "missing from list",
            "threshold",
        ),
    ),
    Capability(
        id="known-words-db",
        title=QT_TRANSLATE_NOOP("Capabilities", "Skip words you already know"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Skip words already in your Anki collection or previously mined."
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("known words", "already known", "skip known", "anki collection", "ignore known", "seen"),
    ),
    Capability(
        id="known-from-reviewed",
        title=QT_TRANSLATE_NOOP("Capabilities", "Count a word as known only after its card has been reviewed"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Readability and the i+1 sentence rule then count a word as known only when its Anki card has been "
            "reviewed at least once. Mining still skips every word that already has a card.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("reviewed", "review state", "known", "i+1", "readability"),
    ),
    Capability(
        id="excluded-decks",
        title=QT_TRANSLATE_NOOP("Capabilities", "Exclude specific Anki decks from 'known'"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Stop chosen decks from counting as known so their words can still be mined."
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("exclude deck", "ignore deck", "deck exclusion", "subdeck"),
    ),
    Capability(
        id="ignore-suspended",
        title=QT_TRANSLATE_NOOP("Capabilities", "Ignore suspended cards"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Words whose only Anki cards are suspended count as unknown, so they can be mined again.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("suspended", "suspend", "ignore suspended", "premade deck"),
    ),
    Capability(
        id="user-known-list",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mark words as known by hand"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Curate your own list of known words -- always applied, survives cache rebuilds, exportable as plain text.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("manage known words", "user list", "mark known", "custom known", "export known words", "txt"),
    ),
    Capability(
        id="known-words-list",
        title=QT_TRANSLATE_NOOP("Capabilities", "Browse every known word"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Manage Known Words lists every word this language counts as known, with where it came from (added "
            "by you, mined by Anki Miner, from Anki) and the date it was added. Search it, filter it by source, "
            "and remove words you added. Words from Anki come back on the next sync.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("known words list", "browse", "source", "remove"),
    ),
    Capability(
        id="import-known-words",
        title=QT_TRANSLATE_NOOP("Capabilities", "Import known words from Kindle, Lute or LWT"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "In Manage Known Words, Import… also reads a Kindle Vocabulary Builder file (vocab.db; words marked "
            "mastered) and Lute or LWT term exports (status 5 and 99).",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("kindle", "vocab.db", "vocabulary builder", "lute", "lwt"),
    ),
    Capability(
        id="export-words",
        title=QT_TRANSLATE_NOOP("Capabilities", "Export words to a CSV file"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Export words… saves the list you are looking at in Manage Known Words, or a finished run's mined "
            "and not-mined words with the reason each was skipped, as a CSV file.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("export", "csv", "word list", "spreadsheet"),
    ),
    Capability(
        id="kana-only-exclude",
        title=QT_TRANSLATE_NOOP("Capabilities", "Exclude kana-only words"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Drop words written without kanji; “Skip all kana-only words (including mixed)” leaves a kanji-only deck.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("kana", "hiragana", "katakana", "kanji only", "script filter", "loanwords"),
        requires="kana_filters",
    ),
    Capability(
        id="number-counters",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mine numbers with their counters"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Card 3本 or 4人 as one word, read with its sound changes (さんぼん, よにん) and defined by the counter.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("number", "counter", "josuushi", "助数詞", "3人", "reading"),
        requires="kana_filters",
    ),
    Capability(
        id="grammar-points",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mine grammar points"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Card sentence grammar such as んだ, でしょう and ください. Turn it off to mine words only.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("grammar", "grammar point", "expression", "文法", "んだ", "です", "ください"),
        requires="kana_filters",
    ),
    Capability(
        id="interjections",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mine interjections"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Card the interjections the dictionary lists, such as えっと, ねえ, あっ and ははは. Off by default.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("interjection", "filler", "exclamation", "感動詞", "間投詞", "えっと", "あっ"),
        requires="kana_filters",
    ),
    Capability(
        id="person-names",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mine person names"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Card people's names, such as 佐藤, 美咲 and 山田太郎. Off by default: a name is no card even when "
            "proper nouns are mined.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("name", "person", "character", "proper noun", "人名", "名前", "固有名詞"),
        requires="kana_filters",
    ),
    Capability(
        id="te-auxiliaries",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mine words after a て-form"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Card やる, いただく, くださる and いい after a て-form, such as 見ていただく and 渡ってもいい. On by default.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("te-form", "auxiliary", "grammar", "て形", "補助動詞", "いただく", "くださる", "てもいい"),
        requires="kana_filters",
    ),
    Capability(
        id="word-lists",
        title=QT_TRANSLATE_NOOP("Capabilities", "Blacklist / whitelist words"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Force-skip or force-allow specific words with your own block/allow lists."
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("blacklist", "whitelist", "word list", "allow list", "block list", "ignore list"),
    ),
    Capability(
        id="sentence-length",
        title=QT_TRANSLATE_NOOP("Capabilities", "Limit sentence length"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Skip sentences longer than a chosen duration or character count."
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "sentences"),
        keywords=("sentence length", "too long", "duration", "char limit", "max length"),
    ),
    Capability(
        id="dedup",
        title=QT_TRANSLATE_NOOP("Capabilities", "One word per sentence"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Mine at most one word from each example sentence. A word whose sentence is taken moves to another "
            "line it appears on, and is skipped only when every one of its lines is taken.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "sentences"),
        keywords=("duplicate", "dedupe", "deduplicate", "repeat", "unique"),
    ),
    Capability(
        id="best-sentence",
        title=QT_TRANSLATE_NOOP("Capabilities", "Pick the clearest sentence"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "When a word appears on several lines, its card uses the line with the fewest unknown words and a "
            "comfortable length instead of the first one. The Word Curator still lists every line.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "sentences"),
        keywords=("best sentence", "clearest sentence", "example sentence", "shortest sentence", "pick sentence"),
    ),
    Capability(
        id="skip-opening-ending",
        title=QT_TRANSLATE_NOOP("Capabilities", "Skip openings, endings and signs"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Leave opening and ending songs, previews and on-screen signs out of mining, Condense and "
            "Readability: lines styled as songs or signs, and lines inside a video's opening, ending and preview "
            "chapters. On by default for new installs; turn it off in Settings → Sentences.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "sentences"),
        keywords=(
            "OP",
            "ED",
            "opening",
            "ending",
            "op/ed",
            "karaoke",
            "signs",
            "typesetting",
            "chapters",
            "lyrics",
            "preview",
        ),
    ),
    Capability(
        id="subtitle-regex",
        title=QT_TRANSLATE_NOOP("Capabilities", "Strip junk from subtitles (regex)"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Remove names, music notes, or bracketed text from subtitles before parsing.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "sentences"),
        keywords=("regex", "brackets", "music notes", "speaker labels", "clean subtitles", "strip", "parentheses"),
    ),
    Capability(
        id="name-wordsets",
        title=QT_TRANSLATE_NOOP("Capabilities", "Skip Japanese names"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Exclude bundled name lists -- surnames, given names, places, companies and products -- from mining.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("names", "surname", "given name", "place names", "proper nouns", "jmnedict", "wordsets"),
        requires="name_wordsets",
    ),
    Capability(
        id="reading-min-occurrence",
        title=QT_TRANSLATE_NOOP("Capabilities", "Require repeat occurrences in a book"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Only mine a word from reading material once it appears a chosen number of times in the book or volume.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("min occurrence", "occurrences", "repeated", "appears n times", "reading threshold"),
    ),
    Capability(
        id="kana-variant-known",
        title=QT_TRANSLATE_NOOP("Capabilities", "Kana spellings count as known"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Treat the kana spelling of a word you know in kanji as known too (on by default).",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("kana variant", "kana spelling", "alternate spelling", "hiragana form", "same word"),
        requires="kana_filters",
    ),
    Capability(
        id="regional-variety",
        title=QT_TRANSLATE_NOOP("Capabilities", "Brazilian or European Portuguese"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Choose which Portuguese variety reads word and sentence audio, and which frequency list setup suggests.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "mining_language"),
        keywords=("portuguese", "brazilian", "european", "regional variety", "variant", "pt-br", "pt-pt"),
        requires="regional_variants",
    ),
    Capability(
        id="hangul-filters",
        title=QT_TRANSLATE_NOOP("Capabilities", "Hangul and hanja word filters"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Exclude hangul-only words, or words that contain hanja.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "filtering"),
        keywords=("hangul", "hanja", "korean", "script filter", "sino-korean"),
        requires="hangul_filters",
    ),
    Capability(
        id="script-variant",
        title=QT_TRANSLATE_NOOP("Capabilities", "Simplified or traditional characters"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Character Set picks the spelling the card front and the dictionary lookup use: Simplified, "
            "Traditional, or As written to keep each word's source spelling. The Traditional Field, under "
            "Settings → Cards & Anki, carries the other spelling when it differs from the front.",
        ),
        category=_CAT_FILTERING,
        target=CapabilityTarget("settings", "mining_language"),
        keywords=(
            "character set",
            "simplified",
            "traditional",
            "script variant",
            "hanzi",
            "as written",
            "简体",
            "繁體",
        ),
        requires="script_variants",
    ),
    # --- Dictionaries, frequency & pitch -----------------------------------
    Capability(
        id="dictionary-chain",
        title=QT_TRANSLATE_NOOP("Capabilities", "Use & order multiple dictionaries"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Add, reorder, and enable/disable the dictionaries used for definitions."
        ),
        category=_CAT_SOURCES,
        target=CapabilityTarget("settings", "dictionaries"),
        keywords=("dictionary", "dictionaries", "order", "priority", "monolingual", "multiple dictionaries"),
    ),
    Capability(
        id="import-dictionary",
        title=QT_TRANSLATE_NOOP("Capabilities", "Import a dictionary file"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Add a Yomitan zip, a StarDict dictionary (its archive or its .ifo file) or a CSV/TSV word list "
            "(term and definition, or term, reading and definition) as a definition source.",
        ),
        category=_CAT_SOURCES,
        target=CapabilityTarget("settings", "dictionaries"),
        keywords=(
            "import",
            "yomitan",
            "add dictionary",
            "custom dictionary",
            "zip",
            "jitendex",
            "jmdict",
            "stardict",
            "freedict",
            "ifo",
            "csv",
            "tsv",
        ),
    ),
    Capability(
        id="update-dictionaries",
        title=QT_TRANSLATE_NOOP("Capabilities", "Keep dictionaries up to date"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Dictionaries that publish updates (Jitendex, JMdict, Wiktionary, Jiten, …) update themselves "
            "once a week; Update Now checks right away.",
        ),
        category=_CAT_SOURCES,
        target=CapabilityTarget("settings", "dictionaries"),
        keywords=("update", "auto update", "latest version", "new version", "revision", "jitendex", "jmdict"),
    ),
    Capability(
        id="frequency-chain",
        title=QT_TRANSLATE_NOOP("Capabilities", "Add frequency lists"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Add and order multiple frequency lists used for ranking and the frequency field."
        ),
        category=_CAT_SOURCES,
        target=CapabilityTarget("settings", "frequency"),
        keywords=("frequency", "freq list", "ranking", "bccwj", "novel", "frequency source"),
    ),
    Capability(
        id="pitch-accent",
        title=QT_TRANSLATE_NOOP("Capabilities", "Pitch accent on cards"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Add pitch-accent information to your cards (numeric or romaji)."
        ),
        category=_CAT_SOURCES,
        target=CapabilityTarget("settings", "pitch"),
        keywords=("pitch", "accent", "intonation", "heiban", "nakadaka", "downstep"),
        requires="pitch",
    ),
    Capability(
        id="card-backfill",
        title=QT_TRANSLATE_NOOP("Capabilities", "Fill missing fields on existing notes"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Fill missing frequency, definition and word-audio fields on already-mined notes, plus pitch and "
            "reading for Japanese and your language's own card fields, and refresh their styling.",
        ),
        category=_CAT_SOURCES,
        target=CapabilityTarget("subtitles", "backfill"),
        # The screen has been called Card Backfill, Backfill and Update Notes
        # across releases; every one of those words stays a keyword. A rename
        # that drops the previous name makes the screen unfindable to exactly
        # the people who already knew it — so the words that found the old
        # Restyle cards… entry land here, on its Styling option. Generic styling
        # words (css, card styling) stay with the card-styling entry.
        keywords=(
            "backfill",
            "update notes",
            "fill fields",
            "pitch",
            "frequency",
            "word audio",
            "pronunciation",
            "existing notes",
            "existing cards",
            "bulk update",
            "old cards",
            "restyle",
            "restyle cards",
            "update styles",
        ),
    ),
    Capability(
        id="asr",
        title=QT_TRANSLATE_NOOP("Capabilities", "Speech-to-text (no subtitles needed)"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Generate subtitles from audio with a local Whisper model when none exist.",
        ),
        category=_CAT_SOURCES,
        target=CapabilityTarget("settings", "subtitles"),
        keywords=("asr", "whisper", "speech to text", "stt", "transcribe", "no subtitles", "subtitle generation"),
    ),
    Capability(
        id="dictionary-storage-folder",
        title=QT_TRANSLATE_NOOP("Capabilities", "Change the dictionary storage folder"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Choose where dictionaries are stored. Dictionaries already installed are not moved. "
            "Restore from Disk and Reimport All are on the same page.",
        ),
        category=_CAT_SOURCES,
        target=CapabilityTarget("settings", "dictionaries"),
        keywords=("storage folder", "move", "disk", "location", "reimport", "restore from disk"),
    ),
    Capability(
        id="asr-acceleration",
        title=QT_TRANSLATE_NOOP("Capabilities", "Speed up subtitle generation (GPU)"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Install CUDA or Vulkan acceleration and the silence-skipping pack for the local Whisper model.",
        ),
        category=_CAT_SOURCES,
        target=CapabilityTarget("settings", "subtitles"),
        keywords=("gpu", "cuda", "vulkan", "acceleration", "vad", "silence", "faster whisper", "slow transcription"),
    ),
    Capability(
        id="alass-tuning",
        title=QT_TRANSLATE_NOOP("Capabilities", "Set up alass (subtitle alignment)"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Download alass, the subtitle re-timing tool, in-app on Linux and Windows; "
            "on macOS install it with Homebrew and point Anki Miner at it.",
        ),
        category=_CAT_SOURCES,
        target=CapabilityTarget("settings", "subtitles"),
        keywords=("alass", "alignment", "binary", "download", "homebrew", "sync settings"),
    ),
    # --- Audio -------------------------------------------------------------
    Capability(
        id="expression-audio",
        title=QT_TRANSLATE_NOOP("Capabilities", "Word pronunciation audio"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Attach word audio to cards from audio packs, JPod101 (Japanese), Google text-to-speech, or "
            "Microsoft Edge text-to-speech (every language). Wikimedia Commons plays recordings of real "
            "speakers from Wiktionary and Lingua Libre, tried before Google TTS in most languages.",
        ),
        category=_CAT_AUDIO,
        target=CapabilityTarget("settings", "audio"),
        keywords=(
            "word audio",
            "pronunciation",
            "jpod101",
            "tts",
            "expression audio",
            "vocab audio",
            "forvo",
            "edge",
            "edge tts",
            "read aloud",
            "wikimedia",
            "commons",
            "wiktionary",
            "lingua libre",
            "native recordings",
        ),
    ),
    Capability(
        id="audio-packs",
        title=QT_TRANSLATE_NOOP("Capabilities", "Import local audio packs"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Use your own local-audio-yomichan packs as a word-pronunciation source."
        ),
        category=_CAT_AUDIO,
        target=CapabilityTarget("settings", "audio"),
        keywords=("audio pack", "local audio", "yomichan audio", "import audio", "nhk", "shinmeikai"),
    ),
    Capability(
        id="sentence-audio",
        title=QT_TRANSLATE_NOOP("Capabilities", "Sentence audio from the video"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Extract the spoken sentence as an audio clip; tune its format and bitrate. Even out audio volume "
            "brings sentence clips and condensed audio to one loudness and fades each clip in and out.",
        ),
        category=_CAT_AUDIO,
        target=CapabilityTarget("settings", "media"),
        keywords=(
            "sentence audio",
            "clip audio",
            "recording",
            "bitrate",
            "audio format",
            "mp3",
            "opus",
            "loudness",
            "normalize",
            "volume",
            "fade",
        ),
    ),
    Capability(
        id="sentence-tts",
        title=QT_TRANSLATE_NOOP("Capabilities", "Sentence audio for reading (TTS)"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Synthesize spoken sentence audio for cards mined from books, manga and pasted text.",
        ),
        category=_CAT_AUDIO,
        target=CapabilityTarget("settings", "media"),
        keywords=("tts", "text to speech", "sentence audio", "reading audio", "synthesized voice"),
    ),
    Capability(
        id="custom-audio-source",
        title=QT_TRANSLATE_NOOP("Capabilities", "Add a custom word-audio source"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Plug your own online pronunciation-audio server into the audio chain by URL template or JSON contract.",
        ),
        category=_CAT_AUDIO,
        target=CapabilityTarget("settings", "audio"),
        keywords=("custom audio", "url template", "json source", "own server", "local audio server"),
    ),
    # --- Media: clips & screenshots ----------------------------------------
    Capability(
        id="screenshots",
        title=QT_TRANSLATE_NOOP("Capabilities", "Screenshots on cards"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Capture a still frame from the scene to put on the card. Crop manga pictures to the speech bubble "
            "shows the bubble and the art around it instead of the whole page.",
        ),
        category=_CAT_MEDIA,
        target=CapabilityTarget("settings", "media"),
        keywords=(
            "screenshot",
            "image",
            "picture",
            "frame",
            "still",
            "snapshot",
            "crop",
            "speech bubble",
            "manga picture",
        ),
    ),
    Capability(
        id="animated-clips",
        title=QT_TRANSLATE_NOOP("Capabilities", "Animated clips (AVIF/WebP)"),
        description=QT_TRANSLATE_NOOP("Capabilities", "Use a short animated clip instead of a still screenshot."),
        category=_CAT_MEDIA,
        target=CapabilityTarget("settings", "media"),
        keywords=("animated", "avif", "gif", "webp", "clip", "motion", "video card"),
    ),
    Capability(
        id="media-timing",
        title=QT_TRANSLATE_NOOP("Capabilities", "Pad or shift audio/screenshot timing"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Add padding or an offset so audio and screenshots line up with the dialogue."
        ),
        category=_CAT_MEDIA,
        target=CapabilityTarget("settings", "media"),
        keywords=("padding", "offset", "timing", "lead in", "trail", "sync", "delay"),
    ),
    # --- Anki cards --------------------------------------------------------
    Capability(
        id="field-mapping",
        title=QT_TRANSLATE_NOOP("Capabilities", "Map data to your note fields"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities", "Choose which note-type field receives the word, sentence, definition, audio, etc."
        ),
        category=_CAT_CARDS,
        target=CapabilityTarget("settings", "anki"),
        keywords=("fields", "field mapping", "note type", "expression field", "sentence field", "definition field"),
    ),
    Capability(
        id="deck-note-type",
        title=QT_TRANSLATE_NOOP("Capabilities", "Choose target deck & note type"),
        description=QT_TRANSLATE_NOOP("Capabilities", "Pick which Anki deck and note type new cards are created in."),
        category=_CAT_CARDS,
        target=CapabilityTarget("settings", "anki"),
        keywords=("deck", "note type", "model", "target deck", "destination"),
    ),
    Capability(
        id="card-styling",
        title=QT_TRANSLATE_NOOP("Capabilities", "Card styling / CSS"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Definitions are styled automatically, including each dictionary's own style. "
            "To refresh the styling on older cards, use Styling in Utilities → Card Backfill.",
        ),
        category=_CAT_CARDS,
        target=CapabilityTarget("subtitles", "backfill"),
        keywords=("css", "style", "card design", "template", "minimal", "appearance"),
    ),
    Capability(
        id="furigana",
        title=QT_TRANSLATE_NOOP("Capabilities", "Furigana / readings"),
        description=QT_TRANSLATE_NOOP("Capabilities", "Include the reading (furigana) for the word on your cards."),
        category=_CAT_CARDS,
        target=CapabilityTarget("settings", "anki"),
        keywords=("furigana", "reading", "kana reading", "ruby"),
        requires="furigana",
    ),
    Capability(
        id="pinyin",
        title=QT_TRANSLATE_NOOP("Capabilities", "Pinyin readings & tone colours"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Put the word's pinyin on your cards, each syllable in its tone's colour -- "
            "the colouring is Colour the reading by tone, under Settings → Cards & Anki.",
        ),
        category=_CAT_CARDS,
        target=CapabilityTarget("settings", "anki"),
        keywords=("pinyin", "tone", "tone colour", "tone color", "reading", "romanisation", "romanization"),
        requires="pinyin",
    ),
    Capability(
        id="tone-colour",
        title=QT_TRANSLATE_NOOP("Capabilities", "Colour the reading by tone"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Colour each syllable of the pinyin or jyutping reading by its tone, under Settings → Cards & Anki.",
        ),
        category=_CAT_CARDS,
        target=CapabilityTarget("settings", "anki"),
        keywords=("tone", "tone colour", "tone color", "pinyin", "jyutping", "cantonese", "reading colour"),
        requires="tone_color",
    ),
    Capability(
        id="measure-word",
        title=QT_TRANSLATE_NOOP("Capabilities", "Measure word field"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Map the Measure Word Field to put the classifier from the dictionary entry on your cards.",
        ),
        category=_CAT_CARDS,
        target=CapabilityTarget("settings", "anki"),
        keywords=("measure word", "classifier", "card fields", "量词", "量詞"),
        requires="measure_word",
    ),
    Capability(
        id="tags",
        title=QT_TRANSLATE_NOOP("Capabilities", "Auto-tag mined notes"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Add tags to every note Anki Miner creates. Card tags can use {series}, {episode} and {volume}. "
            "Each card gets its own show, episode or book volume, for example mined::{series}::{episode} gives "
            "mined::Frieren::03.",
        ),
        category=_CAT_CARDS,
        target=CapabilityTarget("settings", "anki"),
        keywords=("tags", "tag", "label", "series", "episode", "volume", "per-episode tags"),
    ),
    Capability(
        id="anki-connection",
        title=QT_TRANSLATE_NOOP("Capabilities", "Connect to Anki (AnkiConnect)"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Set the AnkiConnect address; Refresh re-checks the connection to your running Anki. If AnkiConnect "
            "is set up with an API key, add it to the address: http://127.0.0.1:8765/?key=YOUR_KEY. Anki Miner "
            "sends it with every request and never writes it to the log.",
        ),
        category=_CAT_CARDS,
        target=CapabilityTarget("settings", "anki"),
        keywords=(
            "ankiconnect",
            "connection",
            "url",
            "port",
            "8765",
            "test connection",
            "cannot connect",
            "api key",
            "apikey",
            "ankiconnect key",
            "password",
        ),
    ),
    Capability(
        id="open-anki-on-start",
        title=QT_TRANSLATE_NOOP("Capabilities", "Open Anki with Anki Miner"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Start Anki when Anki Miner opens, if it isn't already running.",
        ),
        category=_CAT_CARDS,
        target=CapabilityTarget("settings", "anki"),
        keywords=("open anki", "start anki", "launch anki", "auto open", "startup"),
    ),
    Capability(
        id="sync-after-run",
        title=QT_TRANSLATE_NOOP("Capabilities", "Sync Anki after mining"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "After a run that added cards, Anki Miner asks Anki to sync with AnkiWeb. If the sync fails, the "
            "Activity Log says so and the cards stay added.",
        ),
        category=_CAT_CARDS,
        target=CapabilityTarget("settings", "anki"),
        keywords=("sync", "ankiweb", "phone", "ankidroid", "ankimobile"),
    ),
    Capability(
        id="note-type-preset",
        title=QT_TRANSLATE_NOOP("Capabilities", "Fill in field mappings automatically"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Fill in automatically reads your note type's fields and fills every mapping. "
            "Lapis, Kiku and Senren (Japanese only) and Anki Miner Note are recognised and filled completely.",
        ),
        category=_CAT_CARDS,
        target=CapabilityTarget("settings", "anki"),
        keywords=(
            "fill in automatically",
            "auto map",
            "auto map fields",
            "preset",
            "lapis",
            "kiku",
            "senren",
            "anki miner note",
            "note type setup",
        ),
    ),
    Capability(
        id="card-type",
        title=QT_TRANSLATE_NOOP("Capabilities", "Choose the card type"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "For note types with marker fields, such as JP Mining Note, choose which card each word becomes: word and sentence, click, sentence or audio.",
        ),
        category=_CAT_CARDS,
        target=CapabilityTarget("settings", "anki"),
        keywords=("card type", "sentence card", "audio card", "click card", "word card", "marker field", "jpmn"),
    ),
    Capability(
        id="card-order",
        title=QT_TRANSLATE_NOOP("Capabilities", "Create cards in order of appearance"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Add cards to Anki in the order their words appear in the media.",
        ),
        category=_CAT_CARDS,
        target=CapabilityTarget("settings", "anki"),
        keywords=("order of appearance", "card order", "chronological", "sort", "new card order"),
    ),
    Capability(
        id="bold-target-word",
        title=QT_TRANSLATE_NOOP("Capabilities", "Bold the mined word in the sentence"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Wrap the mined word in bold inside the sentence fields on your cards.",
        ),
        category=_CAT_CARDS,
        target=CapabilityTarget("settings", "sentences"),
        keywords=("bold", "highlight", "emphasize", "target word", "sentence formatting"),
    ),
    Capability(
        id="full-sentences",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mine full sentences across subtitle lines"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Join neighbouring subtitle lines, so the card has the whole sentence instead of a fragment.",
        ),
        category=_CAT_CARDS,
        target=CapabilityTarget("settings", "sentences"),
        keywords=("full sentence", "across subtitle lines", "merge lines", "join lines", "split sentence", "fragment"),
    ),
    # --- Appearance & language ---------------------------------------------
    Capability(
        id="themes",
        title=QT_TRANSLATE_NOOP("Capabilities", "Themes, dark mode & zoom"),
        description=QT_TRANSLATE_NOOP("Capabilities", "Switch light/dark themes and adjust UI zoom."),
        category=_CAT_APPEARANCE,
        target=CapabilityTarget("settings", "ui"),
        keywords=("theme", "dark mode", "light mode", "font", "zoom", "color", "appearance", "language"),
    ),
    Capability(
        id="ui-language",
        title=QT_TRANSLATE_NOOP("Capabilities", "Change the app language"),
        description=QT_TRANSLATE_NOOP("Capabilities", "Switch the interface to another language."),
        category=_CAT_APPEARANCE,
        target=CapabilityTarget("settings", "ui"),
        keywords=("language", "ui language", "localization", "locale", "translate interface"),
    ),
    Capability(
        id="custom-themes",
        title=QT_TRANSLATE_NOOP("Capabilities", "Install custom themes"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Add your own theme JSON files and preview every theme in the gallery before applying it.",
        ),
        category=_CAT_APPEARANCE,
        target=CapabilityTarget("settings", "ui"),
        keywords=("custom theme", "theme json", "gallery", "install theme", "colors", "preview"),
    ),
    Capability(
        id="utilities-visibility",
        title=QT_TRANSLATE_NOOP("Capabilities", "Choose the tools on the Utilities tab"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Hide the Utilities tools you do not use, or bring them back, under Settings → Utilities. "
            "A hidden tool keeps its entry here; its Open button leads to that checkbox.",
        ),
        category=_CAT_APPEARANCE,
        target=CapabilityTarget("settings", "utilities"),
        keywords=("hide tools", "show tools", "utilities", "tools tab", "declutter", "customize tabs"),
    ),
    Capability(
        id="settings-search",
        title=QT_TRANSLATE_NOOP("Capabilities", "Search the settings"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Type in the search box at the top of Settings to jump straight to any control.",
        ),
        category=_CAT_APPEARANCE,
        target=CapabilityTarget("settings"),
        keywords=("settings search", "find setting", "where is", "jump to setting"),
    ),
    Capability(
        id="update-check",
        title=QT_TRANSLATE_NOOP("Capabilities", "Check for app updates"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Check for a new Anki Miner version from the Help menu, or toggle the automatic startup check in Settings → General. The Windows installer and the AppImage can install the update themselves and restart.",
        ),
        category=_CAT_APPEARANCE,
        target=CapabilityTarget("settings", "ui"),
        keywords=("update", "new version", "upgrade", "release", "check for updates"),
    ),
    # --- Tools & maintenance (standalone tools plus menu/dialog features) --
    Capability(
        id="media-downloader",
        title=QT_TRANSLATE_NOOP("Capabilities", "Download videos or audio"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Save videos, audio or subtitles from a URL to a folder using yt-dlp, without mining. "
            "Works with any site yt-dlp supports.",
        ),
        category=_CAT_TOOLS,
        target=CapabilityTarget("subtitles", "download"),
        keywords=(
            "download",
            "downloader",
            "yt-dlp",
            "save video",
            "mp3",
            "audio only",
            "subtitles only",
            "subtitle download",
            "url",
        ),
    ),
    Capability(
        id="manga-ocr",
        title=QT_TRANSLATE_NOOP("Capabilities", "Create .mokuro files from manga images"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Run mokuro's OCR on a volume folder or a whole series so Reading → Manga can mine it. "
            "Install mokuro from its setup card on Utilities → Manga OCR.",
        ),
        category=_CAT_TOOLS,
        target=CapabilityTarget("subtitles", "mokuro"),
        keywords=("mokuro", "manga", "ocr", "cbz", "page images", "text detection", "manga-ocr"),
        requires="manga_ocr",
    ),
    Capability(
        id="video-ocr",
        title=QT_TRANSLATE_NOOP("Capabilities", "Read burned-in subtitles from a video into an .srt"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Draw a box where a video's on-screen dialogue appears and Anki Miner reads it into a timed .srt "
            "that Video → Single can mine. Made for game longplays without commentary. It also reads image "
            "subtitles (Blu-ray .sup, DVD .idx/.sub, or an image track inside a video) without a box. Lines with "
            "none of your mining language's letters are left out. Download the OCR engine from the setup card on "
            "Utilities → Video OCR.",
        ),
        category=_CAT_TOOLS,
        target=CapabilityTarget("subtitles", "videoocr"),
        keywords=(
            "ocr",
            "hardsub",
            "burned-in",
            "hardcoded subtitles",
            "longplay",
            "game",
            "meikiocr",
            "srt",
            "sup",
            "pgs",
            "vobsub",
            "idx",
            "image subtitles",
        ),
        requires="video_ocr",
    ),
    Capability(
        id="audiobook-sync",
        title=QT_TRANSLATE_NOOP("Capabilities", "Sync an audiobook to its EPUB"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Transcribe an audiobook and time the book's own sentences to it, writing an .srt the "
            "Audiobooks tab, Reading → Subtitle Files or a reader can use. A second run on the same audio "
            "reuses the saved transcript instead of transcribing again.",
        ),
        category=_CAT_TOOLS,
        target=CapabilityTarget("subtitles", "booksync"),
        keywords=("audiobook", "epub", "sync", "align", "subplz", "immersion reading", "srt", "whisper"),
    ),
    Capability(
        id="audiobook-sync-shelf",
        title=QT_TRANSLATE_NOOP("Capabilities", "Sync a shelf of audiobooks in one run"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "In Utilities → Audiobook Sync, choose Folder and pick a folder that holds one folder per book, each "
            "with its EPUB (or text file) and its audio files. The books sync one after another, in name order.",
        ),
        category=_CAT_TOOLS,
        target=CapabilityTarget("subtitles", "booksync"),
        keywords=("audiobook", "series", "volumes", "several books", "queue", "batch", "folder", "shelf"),
    ),
    Capability(
        id="audiobook-sync-report",
        title=QT_TRANSLATE_NOOP("Capabilities", "See how well an audiobook synced"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "After Audiobook Sync, each book gets a line under the Book card: how many of its sentences got a "
            "subtitle, how much of the narration matched the book, and a grade from A to D. Chapters read out of "
            "book order are found too; sentences the narrator skipped never get a subtitle.",
        ),
        category=_CAT_TOOLS,
        target=CapabilityTarget("subtitles", "booksync"),
        keywords=("grade", "report", "quality", "coverage", "out of order", "foreword", "alignment"),
    ),
    Capability(
        id="readability-report",
        title=QT_TRANSLATE_NOOP("Capabilities", "Check how much of a show, book or manga you can read"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Pick a subtitle file, a book (EPUB or text) or a mokuro manga volume, or a folder of them, to see "
            "the share of words you already know, how many new words there are, and how many lines are i+1. "
            "Uses your Anki cards and known words; nothing is written.",
        ),
        category=_CAT_TOOLS,
        target=CapabilityTarget("subtitles", "readability"),
        keywords=(
            "readability",
            "coverage",
            "comprehension",
            "i+1",
            "known words",
            "difficulty",
            "how hard",
            "percent known",
            "morphman",
            "ankimorphs",
            "novel",
            "jiten",
            "migaku",
        ),
    ),
    Capability(
        id="extract-tracks",
        title=QT_TRANSLATE_NOOP("Capabilities", "Save the subtitles or audio inside a video"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Pick an .mkv or another video, or a folder of them, tick its subtitle or audio tracks and save each "
            "as its own file, copied without re-encoding. A single subtitle is named after its video, so Video "
            "mining finds it. The video is never changed.",
        ),
        category=_CAT_TOOLS,
        target=CapabilityTarget("subtitles", "tracks"),
        keywords=(
            "mkv",
            "extract",
            "mkvextract",
            "mkvtoolnix",
            "demux",
            "embedded subtitles",
            "subtitle track",
            "audio track",
            "ass",
            "srt",
            "sup",
            "pgs",
        ),
    ),
    Capability(
        id="even-out-volume",
        title=QT_TRANSLATE_NOOP("Capabilities", "Even out the volume of existing cards"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Measure the sentence audio on cards already in Anki, then bring the clips that are too quiet or too "
            "loud to one loudness. Only the audio files change, never the notes. There is no undo.",
        ),
        category=_CAT_TOOLS,
        target=CapabilityTarget("subtitles", "volume"),
        keywords=(
            "volume",
            "loudness",
            "normalize",
            "too quiet",
            "too loud",
            "lufs",
            "existing cards",
            "old cards",
        ),
    ),
    Capability(
        id="system-health",
        title=QT_TRANSLATE_NOOP("Capabilities", "System health check"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "See whether Anki, ffmpeg and your resources are ready, with one-click fixes -- open it from "
            "Tools → System Health… or the status-bar badges.",
        ),
        category=_CAT_TOOLS,
        keywords=("health", "status", "ready", "doctor", "diagnose", "checklist", "fix"),
    ),
    Capability(
        id="setup-wizard",
        title=QT_TRANSLATE_NOOP("Capabilities", "Setup wizard"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Re-run the guided first-time setup -- dictionary, Anki connection, deck and note type -- from the Tools menu.",
        ),
        category=_CAT_TOOLS,
        keywords=("wizard", "first run", "onboarding", "guided setup", "start over"),
    ),
    Capability(
        id="download-resources",
        title=QT_TRANSLATE_NOOP("Capabilities", "Download recommended resources"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Get the resources recommended for your mining language (dictionaries, frequency lists, and "
            "pitch-accent data for Japanese) in one click from the Tools menu.",
        ),
        category=_CAT_TOOLS,
        keywords=("recommended", "download resources", "starter pack", "quick setup", "jitendex"),
    ),
    Capability(
        id="desktop-shortcut",
        title=QT_TRANSLATE_NOOP("Capabilities", "Create a desktop shortcut"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Add an Anki Miner launcher to your desktop from the Tools menu.",
        ),
        category=_CAT_TOOLS,
        keywords=("shortcut", "launcher", "desktop icon"),
    ),
    Capability(
        id="export-diagnostics",
        title=QT_TRANSLATE_NOOP("Capabilities", "Export diagnostics for a bug report"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Save a zip of logs and system details to attach to a bug report -- from the Help menu.",
        ),
        category=_CAT_TOOLS,
        keywords=("diagnostics", "logs", "bug report", "support", "zip", "troubleshoot"),
    ),
    Capability(
        id="mini-job-monitor",
        title=QT_TRANSLATE_NOOP("Capabilities", "Mini job monitor"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Pop out a small always-on-top window that tracks the current run -- from the status-bar task menu.",
        ),
        category=_CAT_TOOLS,
        keywords=("monitor", "floating window", "always on top", "watch progress", "background run"),
    ),
    Capability(
        id="session-recovery",
        title=QT_TRANSLATE_NOOP("Capabilities", "Crash & session recovery"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "After an unexpected exit, Anki Miner offers to restore unfinished queues and resume interrupted downloads at the next launch.",
        ),
        category=_CAT_TOOLS,
        keywords=("recover", "restore", "crash", "resume download", "unfinished queue", "power loss"),
    ),
    Capability(
        id="restore-backup",
        title=QT_TRANSLATE_NOOP("Capabilities", "Restore an automatic backup"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Anki Miner backs up your known words, statistics, settings and profiles once a day when it starts, "
            "and keeps the last 7 days. Settings → General → Restore a backup… puts one back the next time the "
            "app starts.",
        ),
        category=_CAT_TOOLS,
        target=CapabilityTarget("settings", "ui"),
        keywords=("backup", "restore", "undo", "lost words", "recover", "rollback"),
    ),
    Capability(
        id="undo-run",
        title=QT_TRANSLATE_NOOP("Capabilities", "Undo a mining run"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Delete the cards a run just created: press View details on the run's result line, then Undo.",
        ),
        category=_CAT_TOOLS,
        keywords=("undo", "delete cards", "delete notes", "revert", "rollback", "mistake", "wrong deck"),
    ),
    Capability(
        id="export-run-words",
        title=QT_TRANSLATE_NOOP("Capabilities", "Export a run's words"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Press View details on a run's result line, then Export words… to save the run's mined and "
            "not-mined words, with the reason each was skipped, as a CSV file.",
        ),
        category=_CAT_TOOLS,
        keywords=("export", "csv", "word list", "spreadsheet", "skipped words", "not mined"),
    ),
    Capability(
        id="keyboard-shortcuts",
        title=QT_TRANSLATE_NOOP("Capabilities", "Keyboard shortcuts"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "See and change every keyboard shortcut: the Word Curator's keys and the app-wide ones for Settings, this guide and each tab.",
        ),
        category=_CAT_TOOLS,
        target=CapabilityTarget("settings", "keyboard"),
        keywords=("shortcuts", "hotkeys", "keybindings", "key bindings", "keyboard", "remap", "rebind", "f1"),
    ),
    Capability(
        id="settings-resource-bundle",
        title=QT_TRANSLATE_NOOP("Capabilities", "Export / import resources"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Pack this language's dictionaries, frequency and pitch lists, ignore list and word lists into one "
            "file, and install them on another machine: Tools → Export Resources… and Import Resources….",
        ),
        category=_CAT_TOOLS,
        keywords=("export resources", "import resources", "bundle", "share", "transfer", "dictionaries", "frequency"),
    ),
    Capability(
        id="settings-profiles",
        title=QT_TRANSLATE_NOOP("Capabilities", "Settings profiles"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Keep several named snapshots of every setting and switch between them from the profile menu "
            "at the top of the window (Manage profiles…).",
        ),
        category=_CAT_TOOLS,
        keywords=(
            "profile",
            "profiles",
            "settings profile",
            "preset",
            "switch settings",
            "multiple setups",
            "different decks",
            "anime vs novels",
        ),
    ),
    Capability(
        id="settings-export-import",
        title=QT_TRANSLATE_NOOP("Capabilities", "Export / import settings"),
        description=QT_TRANSLATE_NOOP(
            "Capabilities",
            "Save every setting to a portable file, load it on another machine, or reset everything to defaults: "
            "Manage profiles…, under This profile.",
        ),
        category=_CAT_TOOLS,
        keywords=("export settings", "import settings", "backup", "transfer", "reset to defaults", "portable"),
    ),
)


def search(query: str, capabilities: frozenset[str] | None = None) -> list[Capability]:
    """Return capabilities matching ``query`` (case-insensitive substring).

    Matches against title, description, and every keyword. An empty/blank query
    returns the full catalogue in registry order. Results preserve registry
    order so the category grouping in the dialog stays stable.

    ``capabilities`` is the active mining language's profile capability set:
    entries whose ``requires`` it lacks are left out, so a Chinese session is
    not offered furigana and a Japanese one is not offered pinyin. ``None``
    gates nothing -- a caller with no language in scope gets every entry.
    """
    pool = [cap for cap in CAPABILITIES if capabilities is None or not cap.requires or cap.requires in capabilities]
    q = query.strip().lower()
    if not q:
        return pool
    out: list[Capability] = []
    for cap in pool:
        haystack = (
            cap.title,
            cap.description,
            QCoreApplication.translate(TRANSLATION_CONTEXT, cap.title),
            QCoreApplication.translate(TRANSLATION_CONTEXT, cap.description),
            *cap.keywords,
        )
        if any(q in part.lower() for part in haystack):
            out.append(cap)
    return out
