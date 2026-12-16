# Experimental video batches

Set `ANKI_MINER_VIDEO_BATCH=pair` in a test process to cut each still and sound with one FFmpeg invocation. The two inputs keep independent seeks. The selected stream, audio settings and image filter come from the ordinary extractor.

The option is off by default. Unset it to use ordinary extraction. It applies to mining and render batches with pictures and audio on local Windows fixed drives. Only progressive 8-bit H.264 Matroska video up to 1080p with one video stream and a zero-based millisecond timeline is eligible. Clips over 30 seconds, animation, audiobooks, network drives, other operating systems and unresolved tracks use ordinary extraction. The separate `media` preview command is unchanged.

A batch stages files privately, checks the source again before publishing and falls back to separate cuts on failure. There is no persistent cache or extra background process.

When pairing normalized MP3, `asetnsamples` splits the filter output after the fades into blocks of at most 8,192 samples. It never pads the final block. This reduces peak memory in the resampler. Builds missing that filter use the ordinary commands. Validate output against the same FFmpeg build.
