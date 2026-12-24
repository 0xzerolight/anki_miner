"""Tests for service_factory DI wiring: expression audio and AnkiService injection."""

import dataclasses
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from anki_miner.config import AnkiMinerConfig, ChainEntry
from anki_miner.gui.utils import service_factory
from anki_miner.languages import AVAILABLE_LANGUAGES
from anki_miner.languages.switching import switch_language
from anki_miner.services.anki_service import AnkiService
from anki_miner.services.definition_service import DefinitionService
from anki_miner.services.expression_audio_fetcher import ChainedExpressionAudioFetcher, JPod101AudioFetcher
from anki_miner.services.frequency.multi_frequency_service import min_rank


@pytest.fixture
def base_config(tmp_path):
    """Config whose on-disk paths live under tmp_path, not ~/.anki_miner."""
    return dataclasses.replace(
        AnkiMinerConfig(),
        dicts_root=tmp_path / "dicts",
        known_words_db_path=tmp_path / "known_words.db",
        stats_db_path=tmp_path / "stats.db",
    )


def test_create_services_wires_expression_audio_fetcher(base_config):
    """create_services returns a Services whose expression_audio_fetcher is a
    ChainedExpressionAudioFetcher wrapping (for the default jpod101-only chain)
    one JPod101AudioFetcher with _delay == config.expression_audio_delay and
    _cache_dir == ANKI_MINER_HOME / 'audio_cache' / 'jpod101'.
    """
    cfg = dataclasses.replace(base_config, expression_audio_delay=0.5)
    services = service_factory.create_services(cfg)

    fetcher = services.expression_audio_fetcher
    assert isinstance(fetcher, ChainedExpressionAudioFetcher)
    assert len(fetcher._fetchers) == 1
    jpod = fetcher._fetchers[0]
    assert isinstance(jpod, JPod101AudioFetcher)
    assert jpod._delay == 0.5
    assert jpod._cache_dir == service_factory.ANKI_MINER_HOME / "audio_cache" / "jpod101"


def test_create_episode_processor_wires_same_fetcher(base_config):
    """create_episode_processor passes the expression_audio_fetcher from
    create_services onto the EpisodeProcessor unchanged.
    """

    class _NullPresenter:
        def show_info(self, msg: str) -> None:
            pass

        def show_warning(self, msg: str) -> None:
            pass

        def show_error(self, msg: str) -> None:
            pass

        def update_progress(self, current: int, total: int, msg: str = "") -> None:
            pass

        def show_result(self, result: object) -> None:
            pass

    cfg = dataclasses.replace(base_config, expression_audio_delay=0.3)
    processor = service_factory.create_episode_processor(cfg, presenter=_NullPresenter())

    fetcher = processor.expression_audio_fetcher
    assert isinstance(fetcher, ChainedExpressionAudioFetcher)
    assert len(fetcher._fetchers) == 1
    jpod = fetcher._fetchers[0]
    assert isinstance(jpod, JPod101AudioFetcher)
    assert jpod._delay == 0.3
    assert jpod._cache_dir == service_factory.ANKI_MINER_HOME / "audio_cache" / "jpod101"


# ---------------------------------------------------------------------------
# AnkiService DI injection (OVH-011/013)
# ---------------------------------------------------------------------------


def test_create_services_reads_word_lists_with_the_language_ladder(base_config, tmp_path):
    """A GB18030 blacklist (Notepad's default in mainland China) used to be dropped."""
    bl = tmp_path / "blacklist.txt"
    bl.write_bytes("的\n了\n是\n".encode("gb18030"))
    cfg = dataclasses.replace(base_config, language="zh", use_blacklist=True, blacklist_path=bl)

    services = service_factory.create_services(cfg)

    assert services.word_list_service is not None
    assert services.word_list_service.is_blacklisted("的") is True


def _whitelist_config(base_config, tmp_path, **overrides):
    wl = tmp_path / "whitelist.txt"
    wl.write_text("太郎\n", encoding="utf-8")
    return dataclasses.replace(base_config, **{"use_whitelist": True, "whitelist_path": wl, **overrides})


def test_parser_rescues_through_the_runs_whitelist(base_config, tmp_path):
    """R1: the parser's force-include predicate is the loaded whitelist's own probe."""
    services = service_factory.create_services(_whitelist_config(base_config, tmp_path))

    assert services.word_list_service is not None
    assert services.subtitle_parser._force_include == services.word_list_service.is_whitelisted


def test_parser_has_no_rescue_under_bypass(base_config, tmp_path):
    """Deck Builder runs bypass: the whitelist is off there, so nothing is rescued at parse."""
    services = service_factory.create_services(_whitelist_config(base_config, tmp_path, bypass_optional_filters=True))

    assert services.subtitle_parser._force_include is None


def test_parser_has_no_rescue_with_the_whitelist_off(base_config, tmp_path):
    services = service_factory.create_services(_whitelist_config(base_config, tmp_path, use_whitelist=False))

    assert services.subtitle_parser._force_include is None


def test_whitelist_fields_are_parse_relevant():
    """Audit L1-006: they shape the parser's rescue, so a reused parser must match them."""
    from anki_miner.services.subtitle_parser import PARSE_RELEVANT_CONFIG_FIELDS

    assert {"use_whitelist", "whitelist_path", "bypass_optional_filters"} <= set(PARSE_RELEVANT_CONFIG_FIELDS)


def test_parser_has_no_rescue_when_the_word_lists_fail_to_load(base_config, tmp_path):
    cfg = dataclasses.replace(base_config, use_whitelist=True, whitelist_path=tmp_path / "missing.txt")

    services = service_factory.create_services(cfg)

    assert services.word_list_service is None
    assert services.subtitle_parser._force_include is None


def test_named_words_rescue_without_a_whitelist_file(base_config):
    cfg = dataclasses.replace(base_config, use_whitelist=True, whitelist_path=None)

    services = service_factory.create_services(cfg, extra_whitelist=frozenset({"魔王"}))

    assert services.word_list_service is not None and services.word_list_service.is_whitelisted("魔王")
    assert services.subtitle_parser._force_include == services.word_list_service.is_whitelisted


def test_named_words_stay_whitelisted_when_a_word_list_file_fails_to_load(base_config, tmp_path):
    """Review Focus 3: a deleted list file must not silently drop the run's named words."""
    cfg = dataclasses.replace(base_config, use_whitelist=True, whitelist_path=tmp_path / "missing.txt")

    services = service_factory.create_services(cfg, extra_whitelist=frozenset({"魔王"}))

    assert services.word_list_service is not None and services.word_list_service.is_whitelisted("魔王")
    assert services.subtitle_parser._force_include == services.word_list_service.is_whitelisted


def test_create_services_uses_provided_anki_service(base_config):
    """When anki_service is passed to create_services, the same instance is
    returned in Services (identity check — no new AnkiService is built)."""
    shared = AnkiService(base_config)
    services = service_factory.create_services(base_config, anki_service=shared)
    assert services.anki_service is shared


def test_create_services_builds_fresh_anki_service_by_default(base_config):
    """Default path (anki_service=None) builds a new AnkiService per call."""
    s1 = service_factory.create_services(base_config)
    s2 = service_factory.create_services(base_config)
    assert s1.anki_service is not s2.anki_service


class _NullPresenter:
    def show_info(self, msg: str) -> None:
        pass

    def show_warning(self, msg: str) -> None:
        pass

    def show_error(self, msg: str) -> None:
        pass

    def update_progress(self, current: int, total: int, msg: str = "") -> None:
        pass

    def show_result(self, result: object) -> None:
        pass


def test_create_episode_processor_reuses_provided_anki_service(base_config):
    """create_episode_processor(..., anki_service=shared) wires the passed
    instance onto the EpisodeProcessor (identity check)."""
    shared = AnkiService(base_config)
    processor = service_factory.create_episode_processor(base_config, _NullPresenter(), anki_service=shared)
    assert processor.anki_service is shared


def test_create_episode_processor_default_builds_fresh_anki_service(base_config):
    """Default path (anki_service=None) builds a fresh AnkiService per call."""
    p1 = service_factory.create_episode_processor(base_config, _NullPresenter())
    p2 = service_factory.create_episode_processor(base_config, _NullPresenter())
    assert p1.anki_service is not p2.anki_service


def test_build_definition_service_reuses_loaded_registry(base_config):
    registry = MagicMock(name="registry")
    providers = [MagicMock(name="provider")]
    registry.build_provider_chain.return_value = providers

    with (
        patch.object(service_factory, "_load_dict_registry", return_value=registry),
        patch.object(service_factory, "DefinitionService") as service_cls,
    ):
        service_factory.build_definition_service(base_config)

    service_cls.assert_called_once_with(base_config, providers=providers, registry=registry)


# ---------------------------------------------------------------------------
# OVH-048: registry.load() OSError routes into load_result.warnings
# ---------------------------------------------------------------------------


class TestRegistryOSErrorInServiceFactory:
    """When the dicts_root scan raises OSError, build_definition_service and
    create_services must survive and produce a working (empty-chain) service."""

    def _empty_chain_config(self, tmp_path: Path) -> AnkiMinerConfig:
        """Config pointing at a non-existent dicts root with an empty chain."""
        return dataclasses.replace(
            AnkiMinerConfig(),
            dicts_root=tmp_path / "dicts",
            known_words_db_path=tmp_path / "known_words.db",
            stats_db_path=tmp_path / "stats.db",
            dictionary_chain=(),
        )

    def test_build_definition_service_survives_oserror_scan(self, tmp_path: Path):
        """build_definition_service does not raise when registry.load() hits OSError."""
        cfg = self._empty_chain_config(tmp_path)
        load_result = service_factory.ServiceLoadResult()

        with patch.object(Path, "iterdir", side_effect=OSError("stale NFS")):
            svc = service_factory.build_definition_service(cfg, load_result)

        assert isinstance(svc, DefinitionService)

    def test_build_definition_service_oserror_routes_warning_via_registry(self, tmp_path: Path):
        """When the OSError is caught by registry.load(), service factory stays alive."""
        cfg = self._empty_chain_config(tmp_path)
        # Make dicts_root exist so is_dir() passes but iterdir() raises.
        dicts_root = tmp_path / "dicts"
        dicts_root.mkdir()
        load_result = service_factory.ServiceLoadResult()

        with patch.object(Path, "iterdir", side_effect=OSError("permission denied")):
            svc = service_factory.build_definition_service(cfg, load_result)

        # Service is functional (empty chain).
        assert isinstance(svc, DefinitionService)

    def test_create_services_survives_oserror_scan(self, tmp_path: Path):
        """create_services returns a valid Services bundle even when the dicts
        root scan raises OSError — GUI stays alive with the empty chain."""
        cfg = self._empty_chain_config(tmp_path)

        with patch.object(Path, "iterdir", side_effect=OSError("permission denied")):
            services = service_factory.create_services(cfg)

        assert isinstance(services.definition_service, DefinitionService)


# ---------------------------------------------------------------------------
# Multi-source frequency wiring (Multiple Additive Frequency Sources)
# ---------------------------------------------------------------------------


class TestFrequencyServiceWiring:
    """create_services builds a MultiFrequencyService from the freqs_root chain."""

    def _import_source(self, freqs_root: Path, tmp_path: Path) -> str:
        """Build one real on-disk frequency source via the importer; return its id."""
        from anki_miner.services.frequency.source_importer import import_frequency_source

        csv = tmp_path / "ranks.csv"
        csv.write_text("rank,word\n1,猫\n2,犬\n3,食べる\n", encoding="utf-8")
        result = import_frequency_source(csv, freqs_root, source_id="testfreq")
        return result.source_id

    def _config(self, tmp_path: Path, *, chain) -> AnkiMinerConfig:
        from anki_miner.config import FreqEntry

        return dataclasses.replace(
            AnkiMinerConfig(),
            dicts_root=tmp_path / "dicts",
            known_words_db_path=tmp_path / "known_words.db",
            stats_db_path=tmp_path / "stats.db",
            freqs_root=tmp_path / "freqs",
            frequency_chain=tuple(FreqEntry(source_id=sid) for sid in chain),
        )

    def test_returns_multi_service_resolving_known_term(self, tmp_path: Path):
        """An enabled chain entry pointing at a real source → a working service."""
        from anki_miner.services.frequency.multi_frequency_service import MultiFrequencyService

        freqs_root = tmp_path / "freqs"
        source_id = self._import_source(freqs_root, tmp_path)
        cfg = self._config(tmp_path, chain=[source_id])

        services = service_factory.create_services(cfg)

        assert isinstance(services.frequency_service, MultiFrequencyService)
        assert services.frequency_service.is_available()
        assert min_rank(services.frequency_service.lookup_all("食べる")) == 3
        # lookup_all reports (display name, rank, display_value); the CSV stem is
        # the source name, and a CSV rank has no display string (None).
        assert services.frequency_service.lookup_all("猫") == [("ranks", 1, None)]
        # Human-readable info line mentions source count + total entries.
        joined = " ".join(services.load_result.info)
        assert "Frequency data loaded" in joined
        assert "3" in joined  # 3 entries

    def test_empty_chain_yields_none(self, tmp_path: Path):
        """No chain entries → frequency inactive → no service."""
        # Import a source on disk but reference none of it in the chain.
        freqs_root = tmp_path / "freqs"
        self._import_source(freqs_root, tmp_path)
        cfg = self._config(tmp_path, chain=[])

        assert cfg.frequency_active is False
        services = service_factory.create_services(cfg)

        assert services.frequency_service is None

    def test_disabled_only_chain_yields_none(self, tmp_path: Path):
        """A chain with only disabled entries is inactive → no service, even
        though the source exists on disk (successor to the removed flag-off
        test: a disabled entry is the new "off")."""
        from anki_miner.config import FreqEntry

        freqs_root = tmp_path / "freqs"
        source_id = self._import_source(freqs_root, tmp_path)
        cfg = dataclasses.replace(
            self._config(tmp_path, chain=[]),
            frequency_chain=(FreqEntry(source_id=source_id, enabled=False),),
        )

        assert cfg.frequency_active is False
        services = service_factory.create_services(cfg)

        assert services.frequency_service is None

    def test_enabled_source_builds_service_without_mapped_field(self, tmp_path: Path):
        """A configured (enabled) source builds the service even when no
        frequency Anki field is mapped and max_frequency_rank is 0 — this guards
        the curation-preview and CSV-export rank surfaces, which read ranks off
        the service, not off the card field."""
        freqs_root = tmp_path / "freqs"
        source_id = self._import_source(freqs_root, tmp_path)
        cfg = self._config(tmp_path, chain=[source_id])

        # Precondition: neither frequency card field mapped, no rank cutoff.
        assert not cfg.anki_fields.get("frequency")
        assert not cfg.anki_fields.get("frequency_sort")
        assert cfg.max_frequency_rank == 0
        assert cfg.frequency_active is True

        services = service_factory.create_services(cfg)

        assert services.frequency_service is not None
        assert services.frequency_service.is_available()

    def test_missing_source_yields_none_without_crash(self, tmp_path: Path):
        """A chain entry whose source is absent on disk → None, no exception."""
        cfg = self._config(tmp_path, chain=["does-not-exist"])

        services = service_factory.create_services(cfg)

        assert services.frequency_service is None

    def test_load_failure_does_not_crash(self, tmp_path: Path):
        """A registry scan that raises is swallowed into a warning, not a crash."""
        source_id = self._import_source(tmp_path / "freqs", tmp_path)
        cfg = self._config(tmp_path, chain=[source_id])

        with patch.object(Path, "iterdir", side_effect=OSError("boom")):
            services = service_factory.create_services(cfg)

        # registry.load() swallows OSError internally → no sources → None.
        assert services.frequency_service is None

    def test_rank_cutoff_without_field_still_builds_service(self, tmp_path: Path):
        """max_frequency_rank>0 with an enabled source but no frequency field
        mapped still builds the service, so ranks attach and the rank-cutoff
        filter keeps the top-N words. Without the service, frequency_rank is
        None for every word and the cutoff filter would drop them all."""
        freqs_root = tmp_path / "freqs"
        source_id = self._import_source(freqs_root, tmp_path)
        cfg = dataclasses.replace(
            self._config(tmp_path, chain=[source_id]),
            max_frequency_rank=10000,
        )
        assert not cfg.anki_fields.get("frequency")
        assert cfg.frequency_active is True

        services = service_factory.create_services(cfg)

        assert services.frequency_service is not None
        # A ranked word resolves → the cutoff filter has real ranks to keep.
        assert min_rank(services.frequency_service.lookup_all("食べる")) == 3


class TestPitchServiceWiring:
    """Pitch activation is derived from the chain having an enabled source — no
    on/off flag, and independent of any mapped pitch Anki field."""

    def _config(self, tmp_path: Path, *, with_source: bool) -> AnkiMinerConfig:
        from anki_miner.config import PitchSourceEntry

        chain: tuple[PitchSourceEntry, ...] = ()
        if with_source:
            from anki_miner.services.pitch_accent.source_importer import import_pitch_source

            csv = tmp_path / "pitch.csv"
            csv.write_text("たべる,食べる,0\nのむ,飲む,1\n", encoding="utf-8")
            source_id = import_pitch_source(csv, tmp_path / "pitch", source_id="testpitch").source_id
            chain = (PitchSourceEntry(source_id),)
        return dataclasses.replace(
            AnkiMinerConfig(),
            dicts_root=tmp_path / "dicts",
            known_words_db_path=tmp_path / "known_words.db",
            stats_db_path=tmp_path / "stats.db",
            pitch_root=tmp_path / "pitch",
            pitch_chain=chain,
        )

    def test_chained_source_builds_service_without_mapped_field(self, tmp_path: Path):
        cfg = self._config(tmp_path, with_source=True)

        assert not any(
            cfg.anki_fields.get(k) for k in ("pitch_position", "pitch_category", "pitch_graph", "pitch_text")
        )
        assert cfg.pitch_active is True

        services = service_factory.create_services(cfg)

        assert services.pitch_accent_service is not None
        assert services.pitch_accent_service.lookup_entry("食べる", "たべる") is not None

    def test_empty_chain_yields_none(self, tmp_path: Path):
        cfg = self._config(tmp_path, with_source=False)

        assert cfg.pitch_active is False
        services = service_factory.create_services(cfg)

        assert services.pitch_accent_service is None

    def test_enabled_entry_missing_on_disk_yields_none(self, tmp_path: Path):
        from anki_miner.config import PitchSourceEntry

        cfg = dataclasses.replace(
            self._config(tmp_path, with_source=False),
            pitch_chain=(PitchSourceEntry("ghost"),),
        )
        assert cfg.pitch_active is True
        services = service_factory.create_services(cfg)
        assert services.pitch_accent_service is None

    def test_missing_enabled_source_warns_and_preserves_remaining_order(self, tmp_path: Path):
        from anki_miner.config import PitchSourceEntry
        from anki_miner.services.pitch_accent.source_importer import import_pitch_source

        pitch_root = tmp_path / "pitch"
        fallback = tmp_path / "fallback.csv"
        fallback.write_text("はし,橋,1\n", encoding="utf-8")
        later = tmp_path / "later.csv"
        later.write_text("はし,橋,2\n", encoding="utf-8")
        import_pitch_source(fallback, pitch_root, source_id="fallback", source_name="Fallback")
        import_pitch_source(later, pitch_root, source_id="later", source_name="Later")
        cfg = dataclasses.replace(
            self._config(tmp_path, with_source=False),
            pitch_chain=(
                PitchSourceEntry("primary"),
                PitchSourceEntry("fallback"),
                PitchSourceEntry("later"),
            ),
        )
        load_result = service_factory.ServiceLoadResult()

        service, registry = service_factory._build_pitch_service(cfg, load_result)

        assert service is not None
        assert registry is not None
        assert [provider.source_id for provider in service.providers] == ["fallback", "later"]
        assert service.lookup_entry("橋", "はし").pattern == "1"
        assert load_result.warnings == [
            "Pitch accent source 'primary' could not be loaded. Reimport it in Settings → Pitch Accent."
        ]

    def test_an_unloadable_source_is_named_as_in_settings(self, tmp_path: Path, monkeypatch):
        from anki_miner.config import PitchSourceEntry
        from anki_miner.services.pitch_accent.provider import IndexedPitchProvider
        from anki_miner.services.pitch_accent.source_importer import import_pitch_source

        csv = tmp_path / "nhk.csv"
        csv.write_text("はし,橋,1\n", encoding="utf-8")
        import_pitch_source(csv, tmp_path / "pitch", source_id="nhk", source_name="NHK Accent")
        cfg = dataclasses.replace(self._config(tmp_path, with_source=False), pitch_chain=(PitchSourceEntry("nhk"),))
        monkeypatch.setattr(IndexedPitchProvider, "load", lambda _self: False)
        load_result = service_factory.ServiceLoadResult()

        service_factory._build_pitch_service(cfg, load_result)

        assert load_result.warnings == [
            "Pitch accent source 'NHK Accent' could not be loaded. Reimport it in Settings → Pitch Accent."
        ]

    def test_backfill_uses_remaining_pitch_source_and_carries_named_warning(self, tmp_path: Path):
        from anki_miner.config import PitchSourceEntry
        from anki_miner.services.card_backfiller import BackfillOptions, scan_backfill
        from anki_miner.services.pitch_accent.source_importer import import_pitch_source

        pitch_root = tmp_path / "pitch"
        fallback = tmp_path / "fallback.csv"
        fallback.write_text("はし,橋,1\n", encoding="utf-8")
        import_pitch_source(fallback, pitch_root, source_id="fallback", source_name="Fallback")
        fields = dict(AnkiMinerConfig().anki_fields)
        fields.update(
            {
                "word": "Expression",
                "expression_reading": "ExpressionReading",
                "pitch_text": "PitchText",
            }
        )
        cfg = dataclasses.replace(
            self._config(tmp_path, with_source=False),
            anki_fields=fields,
            pitch_root=pitch_root,
            pitch_chain=(PitchSourceEntry("primary"), PitchSourceEntry("fallback")),
        )

        class _BackfillAnki:
            def note_type_names(self):
                return [cfg.anki_note_type]

            def ordered_note_type_field_names(self, _note_type):
                return ["Expression", "ExpressionReading", "PitchText"]

            def find_notes(self, _query):
                return [1]

            def notes_info(self, _note_ids):
                return [
                    {
                        "noteId": 1,
                        "fields": {
                            "Expression": {"value": "橋"},
                            "ExpressionReading": {"value": "はし"},
                            "PitchText": {"value": ""},
                        },
                    }
                ]

        bundle = service_factory.create_shared_lookup_services(cfg)
        try:
            plan = scan_backfill(
                _BackfillAnki(),
                cfg,
                bundle,
                BackfillOptions(field_keys=frozenset({"pitch_text"})),
            )
        finally:
            bundle.close()

        assert len(plan.notes) == 1
        assert plan.unavailable_fields == ()
        assert any("primary" in warning for warning in bundle.load_result.warnings)


class TestCompoundMatchingInjection:
    """term_lookup wiring: injected iff toggle on AND an enabled indexed dict."""

    def test_injected_with_enabled_indexed_entry(self, base_config):
        cfg = dataclasses.replace(
            base_config,
            dictionary_chain=(ChainEntry(kind="indexed", dict_id="jmdict-english", enabled=True),),
        )
        services = service_factory.create_services(cfg)
        parser = services.subtitle_parser
        matcher = parser._compound_matcher
        assert matcher is not None
        # The matcher shares the parser's per-instance memoized probe, whose
        # underlying lookup is the definition service's offline existence probe.
        assert matcher._lookup == parser._memoized_attest
        assert parser._term_lookup == services.definition_service.offline_terms_exist
        assert parser._term_rules_lookup == services.definition_service.offline_deinflection_terms_exist

    def test_not_injected_without_indexed_entry(self, base_config):
        cfg = dataclasses.replace(
            base_config,
            dictionary_chain=(),
        )
        services = service_factory.create_services(cfg)
        assert services.subtitle_parser._compound_matcher is None

    def test_not_injected_for_disabled_indexed_entry(self, base_config):
        cfg = dataclasses.replace(
            base_config,
            dictionary_chain=(ChainEntry(kind="indexed", dict_id="jmdict-english", enabled=False),),
        )
        services = service_factory.create_services(cfg)
        assert services.subtitle_parser._compound_matcher is None

    def test_prebuilt_parser_untouched(self, base_config):
        from anki_miner.services.subtitle_parser import SubtitleParserService

        cfg = dataclasses.replace(
            base_config,
            dictionary_chain=(ChainEntry(kind="indexed", dict_id="jmdict-english", enabled=True),),
        )
        prebuilt = SubtitleParserService(cfg)  # no lookup — caller's choice stands
        services = service_factory.create_services(cfg, subtitle_parser=prebuilt)
        assert services.subtitle_parser is prebuilt
        assert services.subtitle_parser._compound_matcher is None


class TestReadingAttestationInjection:
    """reading_lookup wiring: gated ONLY on an enabled indexed dict (the
    morphology merges it serves run regardless of the compound matcher)."""

    def test_injected_with_indexed_entry(self, base_config):
        cfg = dataclasses.replace(
            base_config,
            dictionary_chain=(ChainEntry(kind="indexed", dict_id="jmdict-english", enabled=True),),
        )
        services = service_factory.create_services(cfg)
        parser = services.subtitle_parser
        assert parser._reading_lookup == services.definition_service.offline_term_readings

    def test_not_injected_without_indexed_entry(self, base_config):
        cfg = dataclasses.replace(
            base_config,
            dictionary_chain=(),
        )
        services = service_factory.create_services(cfg)
        assert services.subtitle_parser._reading_lookup is None


# ---------------------------------------------------------------------------
# SharedLookupServices (cross-item reuse bundle for multi-item runs)
# ---------------------------------------------------------------------------


class TestSharedLookupServices:
    """create_shared_lookup_services + create_services(shared_lookup=...)."""

    def _import_freq_source(self, freqs_root: Path, tmp_path: Path) -> str:
        from anki_miner.services.frequency.source_importer import import_frequency_source

        csv = tmp_path / "ranks.csv"
        csv.write_text("rank,word\n1,猫\n2,犬\n3,食べる\n", encoding="utf-8")
        return import_frequency_source(csv, freqs_root, source_id="testfreq").source_id

    def _config(self, tmp_path: Path) -> AnkiMinerConfig:
        from anki_miner.config import FreqEntry, PitchSourceEntry
        from anki_miner.services.pitch_accent.source_importer import import_pitch_source

        pitch = tmp_path / "pitch.csv"
        pitch.write_text("たべる,食べる,0\nのむ,飲む,1\n", encoding="utf-8")
        pitch_id = import_pitch_source(pitch, tmp_path / "pitch", source_id="testpitch").source_id
        source_id = self._import_freq_source(tmp_path / "freqs", tmp_path)
        return dataclasses.replace(
            AnkiMinerConfig(),
            dicts_root=tmp_path / "dicts",
            known_words_db_path=tmp_path / "known_words.db",
            stats_db_path=tmp_path / "stats.db",
            freqs_root=tmp_path / "freqs",
            frequency_chain=(FreqEntry(source_id=source_id),),
            pitch_root=tmp_path / "pitch",
            pitch_chain=(PitchSourceEntry(pitch_id),),
        )

    def test_create_shared_lookup_services_builds_all(self, tmp_path: Path):
        cfg = self._config(tmp_path)
        bundle = service_factory.create_shared_lookup_services(cfg)
        try:
            assert bundle.dictionary_registry is not None
            assert bundle.definition_service is not None
            assert bundle.pitch_accent_service is not None
            assert bundle.frequency_service is not None
            joined = " ".join(bundle.load_result.info)
            assert "Frequency data loaded" in joined
            assert "Pitch accent data loaded" in joined
        finally:
            bundle.close()

    def test_create_services_reuses_shared_bundle_identity(self, tmp_path: Path):
        cfg = self._config(tmp_path)
        bundle = service_factory.create_shared_lookup_services(cfg)
        try:
            services = service_factory.create_services(cfg, shared_lookup=bundle)
            assert services.dictionary_registry is bundle.dictionary_registry
            assert services.definition_service is bundle.definition_service
            assert services.pitch_accent_service is bundle.pitch_accent_service
            assert services.frequency_service is bundle.frequency_service
        finally:
            bundle.close()

    def test_create_services_shared_skips_rebuild(self, tmp_path: Path):
        cfg = self._config(tmp_path)
        bundle = service_factory.create_shared_lookup_services(cfg)
        try:
            with (
                patch.object(service_factory, "_load_dict_registry") as mock_reg,
                patch.object(service_factory, "PitchSourceRegistry") as mock_pitch,
                patch.object(service_factory, "FrequencySourceRegistry") as mock_freq,
            ):
                service_factory.create_services(cfg, shared_lookup=bundle)
            mock_reg.assert_not_called()
            mock_pitch.assert_not_called()
            mock_freq.assert_not_called()
        finally:
            bundle.close()

    def test_create_services_shared_load_result_excludes_shared_messages(self, tmp_path: Path):
        cfg = self._config(tmp_path)
        bundle = service_factory.create_shared_lookup_services(cfg)
        try:
            services = service_factory.create_services(cfg, shared_lookup=bundle)
            joined = " ".join(services.load_result.info)
            assert "Frequency data loaded" not in joined
            assert "Pitch accent data loaded" not in joined
        finally:
            bundle.close()

    def test_create_episode_processor_shared_sets_ownership_false(self, tmp_path: Path):
        from anki_miner.presenters.null_presenter import NullPresenter

        cfg = self._config(tmp_path)
        bundle = service_factory.create_shared_lookup_services(cfg)
        try:
            proc = service_factory.create_episode_processor(cfg, NullPresenter(), shared_lookup=bundle)
            assert proc.owns_lookup_services is False
            assert proc.frequency_service is bundle.frequency_service
            assert proc.definition_service is bundle.definition_service
        finally:
            bundle.close()

    def test_create_episode_processor_default_owner_true(self, tmp_path: Path):
        from anki_miner.presenters.null_presenter import NullPresenter

        cfg = self._config(tmp_path)
        proc = service_factory.create_episode_processor(cfg, NullPresenter())
        try:
            assert proc.owns_lookup_services is True
        finally:
            proc.close()

    def test_bundle_close_is_idempotent_and_never_raises(self):
        from unittest.mock import MagicMock

        definition = MagicMock()
        freq = MagicMock()
        freq.close.side_effect = RuntimeError("boom")
        bundle = service_factory.SharedLookupServices(
            dictionary_registry=MagicMock(),
            definition_service=definition,
            pitch_accent_service=None,
            frequency_service=freq,
            frequency_registry=None,
            pitch_registry=None,
            load_result=service_factory.ServiceLoadResult(),
        )
        bundle.close()  # must not raise despite freq.close raising
        bundle.close()  # idempotent
        assert definition.close.call_count == 2


def _no_tokenizer(*_args, **_kwargs):
    raise AssertionError("a tokenizer was loaded")


@pytest.mark.parametrize("code", AVAILABLE_LANGUAGES)
def test_the_line_parser_loads_no_tokenizer(base_config, code, monkeypatch):
    """create_line_parser (--api media) reads lines without loading the language's engine,
    nor one a profile factory hands its token post-pass (th, yue)."""
    from anki_miner.languages import tagger_provider
    from anki_miner.services import subtitle_parser, tagger

    for module, name in (
        (tagger_provider, "get_tagger"),
        (tagger_provider, "_build"),  # any other binding of get_tagger still builds through it
        (subtitle_parser, "get_tagger"),
        (subtitle_parser, "get_shared_tagger"),
        (tagger, "get_shared_tagger"),
    ):
        monkeypatch.setattr(module, name, _no_tokenizer)
    parser = service_factory.create_line_parser(switch_language(base_config, code))
    assert parser.tagger is None
