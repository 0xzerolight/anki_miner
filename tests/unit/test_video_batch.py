"""Command parity and fallback behavior for video card batches."""

from dataclasses import replace

from anki_miner.services import media_extractor as media


def test_standalone_commands_keep_independent_times_track_and_bitrate(test_config, tmp_path, monkeypatch):
    service = media.MediaExtractorService(
        replace(test_config, audio_bitrate=192, audio_format="mp3", normalize_audio_loudness=True)
    )
    monkeypatch.setattr(media, "resolve_ffmpeg", lambda _: "ffmpeg")
    monkeypatch.setattr(service, "_check_encoder_available", lambda _: True)
    monkeypatch.setattr(service, "_resolve_audio_track_global_index", lambda path, track: 3 if track == 1 else None)
    src = tmp_path / "日本語 movie.mkv"
    assert service._still_command(src, 1.125, tmp_path / "a.jpg", 2) == [
        "ffmpeg",
        "-y",
        "-ss",
        "1.125",
        "-threads",
        "2",
        "-i",
        str(src),
        "-frames:v",
        "1",
        "-vf",
        "scale=iw*sar:ih,setsar=1,scale=-2:'min(720,ih)'",
        "-q:v",
        "2",
        str(tmp_path / "a.jpg"),
    ]
    assert service._audio_command(src, 0.25, 2.125, tmp_path / "a.mp3", 1) == [
        "ffmpeg",
        "-y",
        "-ss",
        "0.25",
        "-t",
        "2.125",
        "-i",
        str(src),
        "-map",
        "0:3",
        "-vn",
        "-acodec",
        "libmp3lame",
        "-b:a",
        "192k",
        "-ac",
        "1",
        "-af",
        "loudnorm=I=-16:TP=-1.5:LRA=11,afade=t=in:d=0.03,afade=t=out:st=2.095:d=0.03",
        "-ar",
        "48000",
        str(tmp_path / "a.mp3"),
    ]
