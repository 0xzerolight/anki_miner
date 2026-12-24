"""Which settings an API call runs with: a profile, a mining language, a one-run overlay.

Read-only by construction: gui_config.json and profile files are parsed with
``_parse_and_migrate(archive_future=False)`` — never ``load_config``, which can
repair or archive files — and nothing is ever saved. The writes live in
settings_write.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace

from anki_miner.cli.api.contract import BAD_RUN_FILE, PROFILE_UNREADABLE, ApiError
from anki_miner.config import AnkiMinerConfig, create_default_config
from anki_miner.gui.utils.config_manager import GUIConfigManager
from anki_miner.gui.utils.profile_store import Profile, ProfileStore
from anki_miner.languages import AVAILABLE_LANGUAGES
from anki_miner.languages.switching import switch_language

logger = logging.getLogger(__name__)

#: The run file's ``config`` keys (proposal, "Run file"). Anything else is BAD_RUN_FILE.
ALLOWED_OVERLAY_KEYS = frozenset(
    {
        "anki_deck_name",
        "anki_note_type",
        "anki_fields",
        "card_type",
        "card_type_marker_fields",
        "allow_duplicate_cards",
        "merge_incomplete_cues",
        "max_parallel_workers",
        "min_frequency_rank",
        "max_frequency_rank",
        "use_blacklist",
        "use_whitelist",
        "max_sentence_duration_seconds",
        "max_sentence_chars",
        "exclude_hiragana_only_words",
        "exclude_katakana_only_words",
        "bold_target_in_sentence",
    }
)
#: Off for every API run (resolve_run_config). A run file may still send them as false,
#: as 3.6.0's run files did; true is refused rather than silently ignored.
FORCED_OFF_KEYS = frozenset({"deduplicate_sentences", "use_i_plus_one_filter"})

#: Before any profile exists the window adopts gui_config.json as "default"
#: (profile_controller); until then the API reports that implicit profile.
IMPLICIT_PROFILE = Profile(id="default", name="Default")


def profiles() -> list[dict[str, object]]:
    """Every profile with its ``id``, ``name`` and whether it is the active one."""
    listed = ProfileStore.list_profiles() or (IMPLICIT_PROFILE,)
    active = _active_id(listed)
    return [{"id": p.id, "name": p.name, "active": p.id == active} for p in listed]


def _active_id(listed: tuple[Profile, ...]) -> str | None:
    if listed == (IMPLICIT_PROFILE,):
        return IMPLICIT_PROFILE.id
    marker = GUIConfigManager.read_active_profile_id()
    return marker if any(p.id == marker for p in listed) else None


def active_profile_id() -> str | None:
    """The id ``profiles`` marks active: ``default`` before any profile exists, None when the marker names none."""
    return _active_id(ProfileStore.list_profiles() or (IMPLICIT_PROFILE,))


def load_profile_config(profile_id: str | None) -> AnkiMinerConfig:
    """The saved settings of *profile_id*; None or the active id reads gui_config.json."""
    listed = ProfileStore.list_profiles() or (IMPLICIT_PROFILE,)
    if profile_id is None or profile_id == _active_id(listed):
        return _live_config()
    try:
        return ProfileStore.read_profile(profile_id)
    except (OSError, ValueError, TypeError) as exc:
        raise ApiError(PROFILE_UNREADABLE, f"Profile {profile_id!r} cannot be read: {exc}") from exc


def _live_config() -> AnkiMinerConfig:
    """gui_config.json, then its .bak, read-only; the defaults when neither exists, as the app does."""
    primary = GUIConfigManager.CONFIG_FILE
    present = [p for p in (primary, primary.with_name(primary.name + ".bak")) if p.exists()]
    if not present:
        return create_default_config()
    for path in present:
        try:
            return GUIConfigManager._parse_and_migrate(path, archive_future=False)
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("API: settings file unreadable: path=%s exc=%s", path, exc)
    raise ApiError(PROFILE_UNREADABLE, "Anki Miner's settings file cannot be read.")


def with_language(config: AnkiMinerConfig, language: object, *, code: str) -> AnkiMinerConfig:
    """*config* switched to *language* the way the window switches (stash or defaults)."""
    if not isinstance(language, str) or language not in AVAILABLE_LANGUAGES:
        raise ApiError(code, f"Unknown mining language: {language!r}")
    return switch_language(config, language)


def apply_overlay(config: AnkiMinerConfig, overlay: Mapping[str, object]) -> AnkiMinerConfig:
    """*overlay* applied the way Settings -> Import applies a file: typed, maps merged per key."""
    overlay = dict(overlay)
    for key in sorted(FORCED_OFF_KEYS & set(overlay)):
        if overlay.pop(key) is not False:
            raise ApiError(BAD_RUN_FILE, f"{key} is always off for API runs: send false, or leave it out.")
    unknown = sorted(set(overlay) - ALLOWED_OVERLAY_KEYS)
    if unknown:
        raise ApiError(BAD_RUN_FILE, f"These config keys are not allowed: {', '.join(unknown)}")
    incoming, invalid = GUIConfigManager._validate_incoming(overlay)
    if invalid:
        raise ApiError(BAD_RUN_FILE, f"These config values have the wrong type: {', '.join(sorted(invalid))}")
    GUIConfigManager._overlay_mapping_fields(incoming, config)
    try:
        return replace(config, **incoming)
    except (ValueError, TypeError) as exc:
        raise ApiError(BAD_RUN_FILE, f"The config was refused: {exc}") from exc


def resolve_run_config(profile_id: str | None, language: object, overlay: Mapping[str, object]) -> AnkiMinerConfig:
    """Profile, then language, then overlay — for this run only, never saved."""
    config = apply_overlay(with_language(load_profile_config(profile_id), language, code=BAD_RUN_FILE), overlay)
    # The caller keeps its own record of what the user knows
    # (proposal, "Calling it"): no known-words subtraction, and no
    # known_words.db file created for it (use_known_words_db initializes one).
    # With nothing known, i+1 would keep only lines holding a single content
    # word, and sentence dedup would erase a named word before the selection
    # runs (audit L5-008/L5-009), so both are off for every API run.
    # Named words are whitelisted for the same reason.
    # Best sentence is off too: a word named without a line keeps its first one
    # (API.md, Choosing the line).
    return replace(
        config,
        include_known_words=True,
        use_known_words_db=False,
        deduplicate_sentences=False,
        use_i_plus_one_filter=False,
        pick_best_sentence=False,
        # Every named word counts as whitelisted (API.md, Z-1): the run passes them
        # as extra_whitelist. The profile's own file applies only while its
        # use_whitelist is on, as it did before.
        use_whitelist=True,
        whitelist_path=config.whitelist_path if config.use_whitelist else None,
        # The caller names its own lines (API.md, Choosing the line): no line is
        # left out behind its back (F-08, ruling R25).
        skip_opening_ending=False,
        # The caller names its own translation track (API.md, secondary_subtitle_file);
        # the auto-pick (F-04) never fills the Translation field behind its back. A
        # passed file still loads: _load_secondary_entries ignores this switch.
        secondary_subtitle_enabled=False,
        # A named word of a reading_file is mined however often the source
        # holds it (Reading's "seen at least N times" would drop it), and a
        # manga card's picture is its text block's crop (API.md, Z-14).
        reading_min_occurrence=1,
        crop_manga_to_text=True,
    )
