"""Volume tool service: real clips, real ffmpeg, the e2e AnkiConnect fake.

The clips are encoded here with the app's own settings, so the numbers the scan
reads and the bytes Apply leaves behind are ffmpeg's, not a mock's. Loudness is
read back with the ``ebur128`` filter, not the ``loudnorm`` pass the service
itself measures with.
"""

from __future__ import annotations

import base64
import dataclasses
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from anki_miner.exceptions import FfmpegNotFoundError, OperationCancelled, SetupError
from anki_miner.services import audio_leveler
from anki_miner.services.anki_service import AnkiService
from anki_miner.services.audio_leveler import (
    Loudness,
    SkipReason,
    VolumeResult,
    _sound_filenames,
    apply_volume,
    gain_for,
    scan_volume,
)
from anki_miner.services.media_extractor import clip_audio_filter
from tests.e2e.fake_ankiconnect import FakeAnkiConnect

#: The fake is a real loopback HTTP server (tests/_network_tripwire.py).
pytestmark = [
    pytest.mark.network,
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg required"),
]

_MODEL = "Lapis"
_MP3 = ("-c:a", "libmp3lame", "-b:a", "96k")
_OPUS = ("-c:a", "libopus", "-b:a", "64k")
#: Speech-like: two harmonics under a syllable-rate envelope, so loudness and peak sit apart.
_VOICE = "(0.5*sin(2*PI*180*t)+0.3*sin(2*PI*560*t))*(0.1+0.9*pow(abs(sin(2*PI*1.7*t)),3))"
#: Near-silence with one sharp click a second: quiet, but with little headroom.
_PEAKY = "0.03*sin(2*PI*300*t)+0.6*exp(-500*mod(t,1))*sin(2*PI*900*t)"
#: Two halves 6 dB apart. Faint enough, the second is under the -70 LUFS gate and
#: joins the average only once raised, so the first gain lands ~2 LU short.
_FAINT = f"if(lt(t,2),1,0.5)*{_VOICE}"


def _encode(dest: Path, *codec: str, seconds: float = 2.5, expr: str = _VOICE, af: str = "anull") -> bytes:
    source = f"aevalsrc='{expr}':s=48000:d={seconds}"
    command = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", source, "-af", af, "-ac", "1", "-ar", "48000"]
    subprocess.run([*command, *codec, str(dest)], check=True, capture_output=True)
    return dest.read_bytes()


def _measure(data: bytes, tmp_path: Path) -> tuple[float, float]:
    """(LUFS, dBTP) through the ebur128 filter."""
    clip = tmp_path / "measured"
    clip.write_bytes(data)
    command = ["ffmpeg", "-hide_banner", "-nostats", "-i", str(clip), "-af", "ebur128=peak=true", "-f", "null", "-"]
    log = subprocess.run(command, check=True, capture_output=True, text=True).stderr
    summary = log[log.rindex("Summary:") :]
    return (
        float(re.search(r"I:\s+(\S+) LUFS", summary).group(1)),
        float(re.search(r"Peak:\s+(\S+) dBFS", summary).group(1)),
    )


def _stream(data: bytes, tmp_path: Path) -> tuple[str, str, str]:
    clip = tmp_path / "probed"
    clip.write_bytes(data)
    command = ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,sample_rate,channels", "-of", "csv=p=0"]
    codec, rate, channels = subprocess.run(
        [*command, str(clip)], check=True, capture_output=True, text=True
    ).stdout.split(",")
    return codec, rate, channels.strip()


@pytest.fixture
def anki():
    with FakeAnkiConnect() as fake:
        fake.seed_model(_MODEL, ["Expression", "SentenceAudio", "ExpressionAudio"])
        yield fake


@pytest.fixture
def config(test_config, anki):
    return dataclasses.replace(
        test_config,
        ankiconnect_url=anki.url,
        anki_note_type=_MODEL,
        anki_fields={
            **dict.fromkeys(test_config.anki_fields, ""),
            "word": "Expression",
            "audio": "SentenceAudio",
            "expression_audio": "ExpressionAudio",
        },
    )


@pytest.fixture
def service(config) -> AnkiService:
    return AnkiService(config)


def _add_note(anki: FakeAnkiConnect, word: str, audio: str, *, deck: str = "Mining", word_audio: str = "") -> None:
    anki.seed_deck(deck)
    fields = {"Expression": word, "SentenceAudio": audio, "ExpressionAudio": word_audio}
    anki._add_note({"deckName": deck, "modelName": _MODEL, "fields": fields})


def _add_media(anki: FakeAnkiConnect, name: str, data: bytes) -> None:
    anki._media[name] = base64.b64encode(data).decode()


class TestGain:
    @pytest.mark.parametrize(
        ("integrated", "true_peak", "expected"),
        [
            (-22.0, -12.0, 6.0),  # room to spare: straight to the target
            (-9.0, 0.5, -7.0),  # loud: turned down, whatever the peak
            (-22.0, -4.0, 2.5),  # stopped by the ceiling
            (-22.0, -2.0, 0.0),  # half a dB of headroom is not worth an encode
            (-22.0, 0.7, 0.0),  # quiet with peaks over the ceiling is never turned down
            (-17.0, -9.0, 0.0),  # exactly 1 LU off is close enough
            (-14.9, -3.0, -1.1),
        ],
    )
    def test_gain(self, integrated, true_peak, expected):
        assert gain_for(Loudness(integrated, true_peak)) == pytest.approx(expected)


def test_every_sound_ref_is_read_with_its_name_unescaped():
    value = "[sound:a&amp;b.mp3]<br>text [sound: c.opus ]"
    assert _sound_filenames(value) == ["a&b.mp3", "c.opus"]


@pytest.fixture
def collection(anki, tmp_path):
    """One clip of every kind; returns the bytes each was stored with."""
    clips = {
        "quiet.mp3": _encode(tmp_path / "a.mp3", *_MP3, af="volume=-14dB"),
        "loud & clear.opus": _encode(tmp_path / "b.opus", *_OPUS, af="volume=7dB"),
        "peaky.mp3": _encode(tmp_path / "c.mp3", *_MP3, seconds=1.2, expr=_PEAKY),
        "full.mp3": _encode(tmp_path / "l.mp3", *_MP3, seconds=1.2, expr=_PEAKY, af="volume=4dB"),
        "mined.mp3": _encode(tmp_path / "d.mp3", *_MP3, af=clip_audio_filter(2.5)),
        "even.mp3": _encode(tmp_path / "e.mp3", *_MP3, af="volume=-2.4dB"),
        "short.mp3": _encode(tmp_path / "f.mp3", *_MP3, seconds=0.25),
        "silent.mp3": _encode(tmp_path / "g.mp3", *_MP3, expr="0"),
        "faint.mp3": _encode(tmp_path / "h.mp3", *_MP3, seconds=4, expr=_FAINT, af="volume=-54dB"),
        "other.wav": _encode(tmp_path / "i.wav", "-c:a", "pcm_s16le"),
        "vorbis.ogg": _encode(tmp_path / "j.ogg", "-c:a", "libvorbis", af="volume=-14dB"),
        "broken.mp3": b"not audio at all",
        "word.mp3": _encode(tmp_path / "k.mp3", *_MP3, af="volume=-14dB"),
    }
    for name, data in clips.items():
        _add_media(anki, name, data)
        if name != "word.mp3":
            _add_note(anki, name, f"[sound:{name.replace('&', '&amp;')}]", word_audio="[sound:word.mp3]")
    _add_note(anki, "second note, same clip", "[sound:quiet.mp3]")
    _add_note(anki, "lost", "[sound:gone.mp3]")
    _add_note(anki, "no audio", "")
    return clips


def _encodes(monkeypatch) -> list[str]:
    """Record the target file of every encode from here on."""
    seen: list[str] = []
    real = audio_leveler._ClipTools.encode

    def encode(self, clip, fmt, gain, dest):
        seen.append(dest.name)
        return real(self, clip, fmt, gain, dest)

    monkeypatch.setattr(audio_leveler._ClipTools, "encode", encode)
    return seen


def test_scan_apply_scan(anki, service, config, collection, tmp_path, monkeypatch):
    notes_before = anki.notes()
    seen: list[tuple[int, int]] = []

    plan = scan_volume(service, config, None, progress=lambda done, total: seen.append((done, total)))

    assert anki.media() == collection  # a scan writes nothing
    assert (plan.scanned, plan.clips) == (15, 13)  # quiet.mp3 counts once, on two notes
    assert seen[-1] == (13, 13)
    assert dict(plan.skipped) == {
        "short.mp3": SkipReason.UNMEASURABLE,
        "silent.mp3": SkipReason.UNMEASURABLE,
        "other.wav": SkipReason.UNSUPPORTED,
        "vorbis.ogg": SkipReason.UNSUPPORTED,
        "broken.mp3": SkipReason.UNREADABLE,
        "gone.mp3": SkipReason.MISSING,
    }
    gains = {change.filename: change.gain for change in plan.changes}
    # mined.mp3 and even.mp3 are close enough; full.mp3 is quiet with no headroom left.
    assert set(gains) == {"quiet.mp3", "loud & clear.opus", "peaky.mp3", "faint.mp3"}
    assert gains["quiet.mp3"] > 10 and gains["loud & clear.opus"] < -8

    encodes = _encodes(monkeypatch)
    result = apply_volume(service, config, plan)

    assert result == VolumeResult(replaced=4, stale=0, failed=())
    assert len(encodes) > 4  # faint.mp3 needed its gain corrected
    after = anki.media()
    assert set(after) == set(collection)  # stored in place: no renamed copy
    assert {name for name in after if after[name] != collection[name]} == set(gains)
    assert anki.notes() == notes_before
    for name in ("quiet.mp3", "loud & clear.opus", "faint.mp3"):
        assert _measure(after[name], tmp_path)[0] == pytest.approx(-16, abs=1.1), name
    integrated, true_peak = _measure(after["peaky.mp3"], tmp_path)
    assert integrated < -25  # still quiet: the ceiling stopped it
    assert true_peak == pytest.approx(-1.5, abs=1.1)
    for name in gains:
        assert _stream(after[name], tmp_path) == _stream(collection[name], tmp_path)
        assert len(after[name]) == pytest.approx(len(collection[name]), rel=0.05), name  # same bitrate

    assert scan_volume(service, config, None).changes == ()


def test_a_stereo_24_khz_clip_keeps_its_format(anki, service, config, tmp_path):
    data = _encode(
        tmp_path / "s.mp3", "-ac", "2", "-ar", "24000", "-c:a", "libmp3lame", "-b:a", "64k", af="volume=-14dB"
    )
    _add_media(anki, "s.mp3", data)
    _add_note(anki, "w", "[sound:s.mp3]")

    assert apply_volume(service, config, scan_volume(service, config, None)).replaced == 1

    assert _stream(anki.media()["s.mp3"], tmp_path) == ("mp3", "24000", "2")
    assert len(anki.media()["s.mp3"]) == pytest.approx(len(data), rel=0.05)


@pytest.fixture
def quiet(anki, tmp_path) -> dict[str, bytes]:
    """Two quiet clips on two decks."""
    data = _encode(tmp_path / "q.mp3", *_MP3, seconds=1, af="volume=-14dB")
    for name, deck in (("one.mp3", "Mining"), ("two.mp3", "Other")):
        _add_media(anki, name, data)
        _add_note(anki, name, f"[sound:{name}]", deck=deck)
    return {"one.mp3": data, "two.mp3": data}


def test_a_deck_limits_the_scan(service, config, quiet):
    plan = scan_volume(service, config, "Other")

    assert (plan.deck, plan.scanned, [c.filename for c in plan.changes]) == ("Other", 1, ["two.mp3"])


def test_a_clip_changed_or_deleted_since_the_scan_is_left_alone(anki, service, config, quiet):
    plan = scan_volume(service, config, None)
    _add_media(anki, "one.mp3", quiet["one.mp3"] + b"\0")
    del anki._media["two.mp3"]

    assert apply_volume(service, config, plan) == VolumeResult(replaced=0, stale=2, failed=())
    assert anki.media() == {"one.mp3": quiet["one.mp3"] + b"\0"}


def test_a_second_apply_of_the_same_plan_changes_nothing(anki, service, config, quiet):
    """What a retry after a failed Apply does to the clips the first one replaced."""
    plan = scan_volume(service, config, None)
    apply_volume(service, config, plan)
    done = anki.media()

    assert apply_volume(service, config, plan) == VolumeResult(replaced=0, stale=2, failed=())
    assert anki.media() == done


def test_a_clip_that_will_not_encode_fails_alone(anki, service, config, quiet, monkeypatch):
    plan = scan_volume(service, config, None)
    real = audio_leveler._ClipTools.encode
    monkeypatch.setattr(
        audio_leveler._ClipTools,
        "encode",
        lambda self, clip, fmt, gain, dest: not clip.name.startswith("0") and real(self, clip, fmt, gain, dest),
    )

    assert apply_volume(service, config, plan) == VolumeResult(replaced=1, stale=0, failed=("one.mp3",))
    assert anki.media()["one.mp3"] == quiet["one.mp3"]


def test_a_clip_that_never_reaches_the_rule_is_not_stored(anki, service, config, quiet, monkeypatch):
    plan = scan_volume(service, config, None)
    monkeypatch.setattr(audio_leveler._ClipTools, "measure", lambda self, clip: Loudness(-30.0, -20.0))
    encodes = _encodes(monkeypatch)

    assert apply_volume(service, config, plan).failed == ("one.mp3", "two.mp3")
    assert len(encodes) == 6
    assert anki.media() == quiet


def test_a_clip_anki_does_not_confirm_is_failed(service, config, quiet, monkeypatch):
    plan = scan_volume(service, config, None)
    monkeypatch.setattr(service, "replace_media_files", lambda paths: {"two.mp3"})

    assert apply_volume(service, config, plan) == VolumeResult(replaced=1, stale=0, failed=("one.mp3",))


def test_a_cancelled_scan_raises(service, config, quiet):
    with pytest.raises(OperationCancelled):
        scan_volume(service, config, None, is_cancelled=lambda: True)


def test_a_cancelled_apply_keeps_finished_rounds(anki, service, config, quiet, monkeypatch):
    monkeypatch.setattr(audio_leveler, "_CLIPS_CHUNK", 1)
    plan = scan_volume(service, config, None)
    done: list[int] = []

    result = apply_volume(
        service, config, plan, progress=lambda n, _total: done.append(n), is_cancelled=lambda: bool(done)
    )

    assert result == VolumeResult(replaced=1, stale=0, failed=())
    assert anki.media()["one.mp3"] != quiet["one.mp3"]
    assert anki.media()["two.mp3"] == quiet["two.mp3"]


def test_a_cancel_mid_round_stores_none_of_it(anki, service, config, quiet, monkeypatch):
    plan = scan_volume(service, config, None)
    encodes = _encodes(monkeypatch)

    result = apply_volume(service, config, plan, is_cancelled=lambda: bool(encodes))

    assert result == VolumeResult(replaced=0, stale=0, failed=())
    assert anki.media() == quiet


def test_no_ffmpeg_is_an_error_not_a_list_of_unreadable_clips(service, config, quiet, tmp_path, monkeypatch):
    monkeypatch.setattr(audio_leveler, "resolve_ffmpeg", lambda _config: str(tmp_path / "nowhere"))

    with pytest.raises(FfmpegNotFoundError):
        scan_volume(service, config, None)


@pytest.mark.parametrize(
    ("fields", "note_type", "message"),
    [
        ({"audio": ""}, _MODEL, "not mapped"),
        ({"audio": "Sound"}, _MODEL, "Sound"),
        ({"audio": "ExpressionAudio"}, _MODEL, "mapped more than once"),
        ({}, "Gone", "is not in Anki"),
    ],
)
def test_an_unusable_note_type_is_refused_before_any_note_is_read(service, config, fields, note_type, message):
    config = dataclasses.replace(config, anki_note_type=note_type, anki_fields={**config.anki_fields, **fields})

    with pytest.raises(SetupError, match=message):
        scan_volume(service, config, None)
