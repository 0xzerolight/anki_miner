"""Business logic services for Anki Miner."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .anki_service import AnkiService
    from .definition_service import DefinitionService
    from .dictionary.providers import IndexedDictProvider
    from .media_extractor import MediaExtractorService
    from .shortcut_service import ShortcutResult, ShortcutService
    from .stats_service import StatsService
    from .subtitle_parser import SubtitleParserService
    from .validation_service import ValidationService
    from .word_filter import WordFilterService


def __getattr__(name: str) -> object:
    # API setup imports the pack installers. Load the mining stack only
    # when a caller asks for one of its services.
    if name == "AnkiService":
        from .anki_service import AnkiService

        return AnkiService
    if name == "DefinitionService":
        from .definition_service import DefinitionService

        return DefinitionService
    if name == "IndexedDictProvider":
        from .dictionary.providers import IndexedDictProvider

        return IndexedDictProvider
    if name == "MediaExtractorService":
        from .media_extractor import MediaExtractorService

        return MediaExtractorService
    if name == "ShortcutResult":
        from .shortcut_service import ShortcutResult

        return ShortcutResult
    if name == "ShortcutService":
        from .shortcut_service import ShortcutService

        return ShortcutService
    if name == "StatsService":
        from .stats_service import StatsService

        return StatsService
    if name == "SubtitleParserService":
        from .subtitle_parser import SubtitleParserService

        return SubtitleParserService
    if name == "ValidationService":
        from .validation_service import ValidationService

        return ValidationService
    if name == "WordFilterService":
        from .word_filter import WordFilterService

        return WordFilterService
    raise AttributeError(name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


__all__ = [
    "SubtitleParserService",
    "WordFilterService",
    "MediaExtractorService",
    "DefinitionService",
    "AnkiService",
    "ValidationService",
    "StatsService",
    "IndexedDictProvider",
    "ShortcutService",
    "ShortcutResult",
]
