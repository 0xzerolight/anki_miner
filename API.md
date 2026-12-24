# Anki Miner mining API

Another program can run Anki Miner without its window. One `mine` call takes an episode and the words to mine, each optionally with the subtitle line its card should use. It reports a note ID for each word, or the reason there is none. The calling program picks the words with its own data.

`mine` writes to Anki only the words it is given. Anki Miner's known-words list is never touched: the calling program keeps its own record of what the user knows. Each `mine` run is counted in Anki Miner's Analytics, as a run started in the app is.

Requirements: Anki running with the AnkiConnect add-on, an offline dictionary, and ffmpeg (bundled with the installers). `fetch` also needs yt-dlp; `transcribe`, `assess` and `sync` need the speech model, `ocr` needs mokuro and `video-ocr` its OCR engine, which `setup` installs.

Sources:
- video episodes (a video file and a subtitle file), including YouTube videos that `fetch` downloads first;
- audiobook episodes (an audio file and a subtitle file);
- books, text, subtitle files and manga volumes, mined without media.

Other commands get a source ready for `mine`: `inspect` says what a source is and what it still needs, `extract` copies a subtitle track out of a video, `transcribe` and `video-ocr` make a subtitle where there is none, `retime` fits a subtitle to its video, `sync` times a book to its audiobook, and `ocr` reads a manga volume. `assess` reports what the speech model hears in short clips, such as a card's audio.

## Calling it

| Install | Program |
|---|---|
| pip | `anki-miner` |
| Linux .deb | `/usr/bin/anki-miner` |
| Linux AppImage | `./AnkiMiner-<version>-Linux-x86_64.AppImage` |
| macOS | `/Applications/AnkiMiner.app/Contents/MacOS/AnkiMiner` |
| Windows | `%LOCALAPPDATA%\Programs\AnkiMiner\AnkiMiner.exe` |

```
AnkiMiner --api mine RUN_FILE
AnkiMiner --api check --language CODE [--profile ID] [--mine-only]
AnkiMiner --api version
AnkiMiner --api profiles
AnkiMiner --api settings-export --language CODE --out FILE [--profile ID] [--no-keys]
AnkiMiner --api settings-import FILE --language CODE (--name NAME | --profile ID)
AnkiMiner --api render RUN_FILE
AnkiMiner --api media MEDIA_FILE
AnkiMiner --api setup --language CODE --progress FILE [--profile ID] [--speech-model [--model NAME]] [--ocr]
AnkiMiner --api fetch FETCH_FILE
AnkiMiner --api inspect INSPECT_FILE
AnkiMiner --api extract EXTRACT_FILE
AnkiMiner --api transcribe TRANSCRIBE_FILE
AnkiMiner --api video-ocr VIDEO_OCR_FILE
AnkiMiner --api retime RETIME_FILE
AnkiMiner --api sync SYNC_FILE
AnkiMiner --api ocr OCR_FILE
AnkiMiner --api assess ASSESS_FILE
AnkiMiner --api session
```

Each call writes one JSON line to stdout: its verdict. Exit code 0 means the verdict was written; any other exit code is a crash.

stderr carries free-form diagnostics and the output of child processes such as ffmpeg. Read it or send it to `DEVNULL`: an unread stderr pipe can fill up and stall the call.

The log goes to `anki_miner.api.log` in Anki Miner's data folder (`~/.anki_miner`, or `ANKI_MINER_HOME` when set).

On Windows, `AnkiMiner.exe` is a GUI-subsystem program: a caller that captures stdout gets the verdict, but `cmd.exe` shows nothing.

A verdict:

```json
{"schema": 1, "command": "mine", "ok": true, "error": null, "message": null,
 "runs": [{"run_id": "job-1234-ep05", "ok": true, "error": null, "message": null, "file": "result-1.json",
           "failure_is_transient": false}]}
```

- A call refused as a whole has `ok: false`, an `error` code, a `message` and `runs: []`.
- With several runs, `ok` is false if any run failed. Each run carries its own `error` and `message`, and the top-level `error` stays null.
- A run's `failure_is_transient` is true when running it again later can get past its failure: a dropped connection, a web article that could not be fetched for now, and the YouTube failures listed under `fetch`.
- `check`, `version`, `profiles`, `settings-import`, `setup` and `inspect` put their answer in `result`.

`mine` runs one at a time, and beside an open window that is not mining. It gives `BUSY` in two cases, and the `message` says which:
- the Anki Miner window is mining, or its Word Curator is open;
- another command-line or API run is working.

`settings-import` and `setup` change settings, so they also give `BUSY` while any Anki Miner window is open, including one opened past its "already running" warning.

A run beside the window does not stop the window from mining. If both add the same word, Anki keeps the first, and the other reports it `refused`. Importing, removing or downloading dictionaries in the window while a run works can fail (on Windows the run holds them open); do it again after the run.

A dry run, `render` and `media` take no lock.

`check`, `version`, `profiles`, `settings-export`, `inspect` and the commands that make files (`fetch`, `extract`, `transcribe`, `video-ocr`, `retime`, `sync`, `ocr`, `assess`) run at any time, beside the window too. On Windows every call holds the app's mutex, so the installer waits for it.

## Several calls in one process

Check for `card-session` in the features from `--api version`. If present, a caller making several cards can start `AnkiMiner --api session` once and reuse its pipes. Otherwise use separate calls as above.

Write one UTF-8 JSON array of strings per line to stdin, without the `--api` prefix. End each line with a newline and flush. Read the usual verdict line from stdout before sending the next request. For example, these are three separate requests.

```jsonl
["version"]
["profiles"]
["check", "--language", "ja"]
```

Supported commands are `version`, `profiles`, `check`, `settings-export`, `mine`, `render` and `media`. A malformed request, an unsupported command or a line over 64 KiB (including the newline) gets `BAD_ARGUMENTS`. A command failure still leaves the session ready for the next request.

An optional UTF-8 byte order mark is accepted. Use a short-lived session for a burst of work. Close it before installing or updating Anki Miner or a language or speech pack. Loaded dictionaries and pack paths persist until exit, and on Windows an open process may block the installer. Each call gets its own arguments, settings lookup, cancellation state and usual lock rules. No run lock is held while waiting for another command. Close stdin when finished and wait for exit. EOF does not cancel an active call. Use the usual cancel file for a running job. If the process dies before a verdict arrives, check the results and Anki before retrying a possible write.

## The run folder

`run_dir` must exist. Each episode uses `<run_dir>/<run_id>/`; a `run_id` is 1 to 64 letters, digits, `-` and `_`, other than a Windows device name (`CON`, `PRN`, `AUX`, `NUL`, `COM1` to `COM9`, `LPT1` to `LPT9`, in any letter case). The run_ids of one file must differ in more than letter case. Files Anki Miner writes are UTF-8 without a BOM and are replaced atomically; the JSON files it reads may start with one. A command's JSON file may be up to 8 MiB.

| File | Written by | Content |
|---|---|---|
| `progress.json` | mine, render, and the commands that make files | the current stage while a run works |
| `result-<n>.json` | mine | one per `mine` of that `run_id`; `n` counts up from 1 |
| `render-<n>.json` | render | one per `render` of that `run_id` |
| `render-<n>/` | render | the media its fields name; the caller deletes them |
| `media-<n>.json` | media | one per `media` of that `run_id` |
| `media-<n>/` | media | the clips and pictures it cut; the caller deletes them |
| `<command>-<n>.json` | fetch, extract, transcribe, video-ocr, retime, sync, ocr, assess | one per run of that `run_id` that ended; names the files below |
| `<command>-<n>/` | fetch, extract, transcribe, video-ocr, retime, sync | the files the run made; kept until the caller deletes them |
| `inspect-<n>.json` | inspect | a source's unit list |
| `cancel` | the caller | stops a `mine`, `render` or file-making run (see Cancelling) |
| `media/` | mine, render, and the commands that make files | a run's temporary files, removed before it ends |

A run folder serves one call at a time: calls on the same `run_id` share its `progress.json`, `cancel` file and `media/`. Calls on different `run_id`s can run side by side.

Mining a `run_id` again starts over and writes the next `result-<n>.json`; earlier results stay. The folder belongs to the caller, who deletes it when done.

## mine

The run file:

| Key | Value |
|---|---|
| `schema` | `1` |
| `run_dir` | an existing folder |
| `profile` | a profile `id` as `profiles` lists it; `null` or left out is the active profile |
| `language` | the mining language code (`ja`, `zh`, `ko`, …) |
| `config` | optional settings for this run only (below) |
| `episodes` | one or more episodes; several in one call share one dictionary load |
| `dry_run` | `true`: report what the run would do, without cutting media or writing to Anki (below) |
| `sentence_only` | `render` only (see render) |
| `prepared_media` | see Optional prepared video pairs |

The settings come from the chosen profile:
- The active profile reads the settings the window uses. Before Anki Miner was ever set up, those are the defaults, as in the app.
- Any other profile reads that profile's file. A profile that does not exist or cannot be read gives `PROFILE_UNREADABLE`, never the defaults.

The settings then switch to `language` the way the window's language switch does, and `config` is applied on top. Nothing is saved.

Allowed `config` keys:
- `anki_deck_name`, `anki_note_type`, `anki_fields`, `card_type`, `card_type_marker_fields`
- `allow_duplicate_cards`, `merge_incomplete_cues`, `max_parallel_workers`
- `min_frequency_rank`, `max_frequency_rank`, `use_blacklist`, `use_whitelist`, `bold_target_in_sentence`
- `max_sentence_duration_seconds`, `max_sentence_chars`, `exclude_hiragana_only_words`, `exclude_katakana_only_words`

`anki_fields` and `card_type_marker_fields` merge key by key into the profile's. An unknown key, a value of the wrong type, or a value Anki Miner's settings refuse gives `BAD_RUN_FILE`. The ranges themselves are not checked.

API runs never subtract words the user already knows (Anki's cards, the known-words list, the ignore list): the caller names only words it wants mined. For the same reason the sentence rules are off (one card per sentence and i+1): `deduplicate_sentences` and `use_i_plus_one_filter` may be sent as `false`; `true` gives `BAD_RUN_FILE`. Every named word also counts as whitelisted for its episode: it gets past the profile's optional filters, the name lists and the part-of-speech and script rules, as a word in the profile's whitelist does. The profile's own whitelist still applies to its own words when `use_whitelist` is on. The whitelist never rescues particles, auxiliaries and other grammar words, but one named with its line is made from that line (see Choosing the line). The dictionary check, Anki's duplicate check and, unless `allow_duplicate_cards` is on, the merge of words that share one dictionary entry still apply. API runs keep every subtitle line: Skip openings, endings and signs is off for them.

An episode:

| Key | Value |
|---|---|
| `run_id` | required |
| `video_file`, `subtitle_file` | a video episode's files; a relative path is taken from the folder `mine` runs in |
| `audio_file`, `subtitle_file` | instead, an audiobook episode's files (see Audiobooks) |
| `reading_file` | instead, a book, text, subtitle file, manga volume or web address mined without media (see Books, text and manga) |
| `words` | required: the words to mine (below) |
| `subtitle_offset` | seconds added to every subtitle time; `0` when left out (the profile's offset is not used) |
| `audio_track_override` | 0-based audio track (0 or more), or `null` to find the mining language's track. A track the file does not have falls back to the automatic choice |
| `source_label_override` | the card's Source text instead of `<series> — <episode>` |
| `secondary_subtitle_file`, `secondary_subtitle_offset` | a second-language track for the sentence translation field. API runs never pick a translation track themselves; pass `secondary_subtitle_file` |
| `series_name_override`, `episode_name_override` | instead of the video's folder and file names |
| `tags` | added to the profile's tags on this episode's cards |

An episode names exactly one of `video_file`, `audio_file` and `reading_file`.

A word:

| Key | Value |
|---|---|
| `word` | required: the word's card front (`mined_form`), or its dictionary form |
| `line_start` | the start of the line to use, in seconds, as written in the subtitle file |
| `line_text` | text the line to use contains |
| `unit_index` | a reading source's unit, as `inspect` lists it (reading episodes only) |
| `line_expansion` | `[before, after]`: the lines merged into the sentence and the clip |
| `line_skip` | merged lines whose text the sentence leaves out, by their offset from the chosen line (`-1` the line before, `1` the line after); the clip still covers them |
| `surface` | the word as written on its line, when it differs from `word` (走り出した for 走り出す) |
| `reading` | its reading, to choose among dictionary entries |

- **Matching the word.** `word` is compared after Unicode NFC normalization. It names the word whose card front equals it, else one whose dictionary form does, else one that matches through the fold: the comparison the language uses for one card per run (Chinese Simplified and Traditional, letter case). 头发 names 頭髮 on a Traditional subtitle, and the card keeps the subtitle's spelling. With a line named, only words on that line count (see Choosing the line); with none, it is the first such word, on its own line.
- **Choosing the line.** A word can be mined from any line it appears on. The run analyzes the whole episode but only builds alternate sentences for words that could match a request.
  - `line_start` names the line starting nearest to it; a tie goes to the earlier line. A reading source names its unit with `unit_index` instead (see Books, text and manga). `line_text` names the first line containing it, compared after the cleaning the subtitle lines get (markup, speaker tags, furigana readings, the profile's text filter) and NFKC normalization, with whitespace ignored, so a whole line copied from the file matches. With both, `line_start` wins.
  - On the named line the word is the one whose card front equals `word`, else whose dictionary form does, else that matches through the fold.
  - When the episode produces no such word on that line, the run makes the word from the line: it finds `surface` (else `word`) in the line, compared as `line_text` is, first match. The card's front is `word` (through the fold, the line's spelling, or the episode's own front when only a surface matched); its reading is `reading`, else the one the episode or the parser gives the word, else the dictionary's when it has only one; its sentence, clip and picture are that line's, the match in bold when bold is on. The row says `from_line: true`. A word the dictionary check or the merge removed is never made from a line. Not in the line: `not_found`.
  - With neither key, or a `line_text` no line contains, the word keeps its own line: its first in the episode.
- **Merging lines.** Left out, `line_expansion` is the automatic merge Anki Miner gives the chosen line (none with `merge_incomplete_cues` off); `[0, 0]` means no merge. Merged lines stop at the file's ends and at 30 seconds including the audio padding, as in the Word Curator. Lines after the chosen one are added first, then lines before.
- **Leaving a merged line out.** `line_skip` takes a line's text out of the sentence while the clip still runs over it, for a line the subtitle repeats: with `line_expansion` `[0, 2]`, `line_skip` `[2]` keeps the third line's time and drops its text. Furigana, reading and bold are made over the sentence as kept. A skipped line the 30-second limit left out of the merge changes nothing.
- **Repeats.** When two entries reach the same word (fronts compared as one card per run compares them), the first mines it and the rest come back `duplicate`. Entries for a word the run never produced, or that the dictionary check removed, all share that status (`not_found` or `no_definition`).
- **Refusals.** These refuse the whole call with `BAD_RUN_FILE` before anything runs: an empty or non-string `word`, `line_text`, `surface` or `reading`, a negative or non-finite `line_start`, a negative `line_expansion`, or a `line_skip` without `line_expansion`, with 0, or with an offset outside `line_expansion`.

Before any episode runs, `mine` checks:
- the language pack;
- a dictionary, frequency list, pitch list or audio pack that needs re-importing;
- ffmpeg and ffprobe;
- the Anki deck, note type and field mapping;
- the offline dictionary.

A failure refuses the call with `SETUP_ERROR`, or with `ANKI_UNREACHABLE` when Anki does not answer or is busy syncing. Per episode, a video that does not open, or has no picture while a picture field is mapped, gives `VIDEO_UNREADABLE`, an audio file `AUDIO_UNREADABLE`, a reading source `SOURCE_UNREADABLE`, and a subtitle file that cannot be read, the secondary one included, gives `SUBTITLE_UNREADABLE`; the other episodes still run. A call whose episodes are all reading sources needs no ffmpeg.

Episodes run one at a time, and each run's `result-<n>.json` is written as it ends, before the next starts. Nothing is retried: mine the same `run_id` again with any subset of the words. The media is cut again, and a word Anki now has comes back `duplicate` (with `allow_duplicate_cards` on, a word already in the run's deck).

`mine` writes to Anki, to its run folder, and, in Anki Miner's data folder, to Analytics, the pronunciation-audio cache (both shared with the app) and the API log. An API run never syncs Anki, even with "Sync Anki after mining" on.

`result-<n>.json`:

```json
{"schema": 1, "run_id": "job-1234-ep05", "dry_run": false, "outcome": "success",
 "anki_write_state": "note_write_confirmed", "failure_is_transient": false,
 "error": null, "message": null, "media_store_failures": 0,
 "words": [{"word": "約束", "mined_form": "約束", "status": "created", "note_id": 1727000000001,
            "from_line": false, "media_missing": [], "line_start": 812.3, "sentence": "…",
            "start": 812.3, "end": 815.0, "unit_index": null, "location": null, "filter": null,
            "reason": null},
           {"word": "頑張る", "mined_form": null, "status": "not_found", "note_id": null,
            "from_line": false, "media_missing": [], "line_start": null, "sentence": null,
            "start": null, "end": null, "unit_index": null, "location": null, "filter": null,
            "reason": null}]}
```

- `outcome` is `success`, `failed` or `cancelled`. `error` and `message` say why a run failed.
- `anki_write_state` is `no_note_write`, `note_write_uncertain` or `note_write_confirmed`. After a failure with `note_write_uncertain`, check Anki before running the same words again.
- `failure_is_transient` is true when the failure was a dropped connection that running again could get past.
- `words` has one row per entry, in the run file's order. `status` is one of:

| Status | Meaning |
|---|---|
| `created` | a note was added; `note_id` is its ID |
| `duplicate` | Anki already has the word, or an earlier entry named the same word |
| `refused` | Anki added no note and reported no duplicate; `reason` has Anki's message |
| `no_definition` | no dictionary defines it |
| `media_failed` | no card: its picture could not be cut (its audio clip, when no picture field is mapped) |
| `not_found` | the episode does not produce the word, or the merge of words that share one dictionary entry removed it (then `filter` says `duplicate-expression`) |
| `not_attempted` | the run stopped (cancelled or failed) before reaching it |
| `uncertain` | its note was being added when the connection failed; check Anki before mining it again |
| `ready` | dry run only: the run would mine it |
| `rendered` | render only: its note's fields and media are in the run folder |

- `reason` is Anki's own message on a `refused` word, `null` when Anki gave none, and `null` on every other status. A note Anki refuses stops only its own word: the run adds the others. When Anki's check before adding refuses every note, the run fails.
- `media_missing` lists `picture` and `audio` when that clip or picture could not be cut. Missing pronunciation audio is not reported.
- `media_store_failures` counts the media files Anki could not store during the run.
- `word` is the entry's own; `mined_form` is the card front it matched.
- `line_start` is the start of the chosen line as written in the subtitle file.
- `from_line` is `true` for a word made from its named line.
- `sentence`, `start` and `end` are the merged sentence and its window in the video, without the audio padding.
- `unit_index` and `location` are a reading word's unit and its location (`p.12`, a chapter title, `¶3`); `null` for video and audio episodes, where a reading word has `line_start`, `start` and `end` null instead.
- Every key is always present. `filter` is `duplicate-expression` on a `not_found` word that the merge of words sharing one dictionary entry removed, with `mined_form` set to the word it merged into; otherwise `null`.

## Audiobooks

An episode with `audio_file` (`.m4b`, `.mp3`, `.m4a`, `.aac`, `.ogg`, `.opus`, `.flac`, `.wav`) and `subtitle_file` is mined as the Audiobooks tab mines one:
- the clip is cut from the audio;
- the picture is the file's embedded cover, or none when it has none;
- left out, `series_name_override` is `Audio` and `episode_name_override` is the file's name without its extension.

It takes every key a video episode takes. An audio file that does not open gives `AUDIO_UNREADABLE`. Its subtitle can come from `sync` (a book read aloud) or `transcribe`. `render`, a dry run and `media` take `audio_file` too.

## Books, text and manga

An episode with `reading_file` mines what Reading mines, without a clip:
- a book: `.epub`, `.txt` (Aozora too) or `.pdf` (its text layer);
- a subtitle file with no video: `.srt`, `.ass`, `.ssa`, `.vtt`, `.smi`, `.lrc`;
- a manga volume: a `.mokuro` file, or a `.cbz`/`.zip` or page folder with its `.mokuro` beside it (`ocr` makes one);
- a web address (`http://` or `https://`), whose article is fetched and read as text.

A path of any other kind gives `BAD_RUN_FILE`. A reading episode also takes `source_label_override`, `series_name_override`, `episode_name_override` and `tags`. `subtitle_file`, `subtitle_offset`, `audio_track_override`, `secondary_subtitle_file`, `secondary_subtitle_offset` and a word's `line_start` give `BAD_RUN_FILE`.

The lines are the source's units, numbered from 0 in order: a book's or a text's sentences, a subtitle file's cues, a manga page's text blocks. `inspect` lists them.
- `unit_index` names a unit, and wins over `line_text`. A unit past the source's end gives `not_found`.
- `line_text` names the first unit containing it, compared as for subtitle lines.
- When no word of the episode names a `unit_index`, a unit that holds a requested `line_text` exactly as one or more whole sentences, among more text, is cut around it for the run: the text before, the named text, the text after, never inside another requested `line_text`. A unit is one sentence of the splitter, which never ends a sentence inside 「…」, so a long quoted speech is one unit; cut this way, the card's sentence is the sentence that was named, not the whole speech. A `line_text` that is part of a sentence cuts nothing. The units `inspect` lists, and a row's `unit_index`, are the source's own.
- With neither, the word keeps its first unit.
- A word the source does not produce on its named unit is made from it, as from a subtitle line.
- `line_expansion` merges neighbouring units into the sentence, stopping only at the source's ends: units have no times, so there is no 30-second limit. Left out, units are not merged. `line_skip` leaves merged units out of the sentence.

Each card has the sentence and no clip.
- **Picture:** a manga card's picture is the crop of its text block on the page, even when the profile shows the whole page. A book's is its cover (EPUB). Text, PDF and subtitle sources have none.
- **Source:** reads `<title> @ <location>` as Reading's cards do, `<location>` being the unit's. `source_label_override` replaces `<title>`.
- **Merged units:** a card keeps its named unit's picture and location when `line_expansion` merges others in.
- **Repeats:** every named word is mined however few times the source holds it.

A source that does not load gives `SOURCE_UNREADABLE`, with the reason:
- a damaged file, or a PDF with no text layer;
- a folder holding several volumes (name one);
- a volume with no `.mokuro` yet ("Run ocr on it first");
- a web article that could not be fetched (`failure_is_transient` says whether running again later can get past it).

A cancel while the source loads stops the run, and its result lists every word `not_attempted`. A unit's index stays the same for the same file, language and app version; a web article's can change with the page.

## A dry run

`dry_run: true` runs the same file without cutting media or writing anything to Anki, and needs neither Anki nor ffmpeg. It does not open the video or audio either, so a `video_file` or `audio_file` that does not open shows up only on a real `mine`. It runs any time, beside calls on other `run_id`s. Each word the run would mine comes back `ready`, `no_definition` (a word made from its line that no offline dictionary defines) or, when Anki answers, `duplicate`; the others as for `mine`. The result file says `"dry_run": true`.

## render

`render` takes the same run file as `mine` (`dry_run: true` gives `BAD_RUN_FILE`) and does everything `mine` does up to the notes. Instead of adding them, it writes each word's note fields and media to the run folder. Nothing goes to Anki and there is no duplicate check, so a word Anki already has is rendered too; Anki must still answer, for the note type's fields. It runs any time, beside calls on other `run_id`s. `render-<n>.json` has the result file's keys except `anki_write_state` and `dry_run`. A word that became a note is `rendered`; its row adds `fields` (the note's fields by Anki field name) and `files` (the files they name, as paths in the run folder: `render-<n>/<name>`). `<name>` is the one `mine` sends Anki (Anki may shorten a very long one): store the file under it and update a note with the fields as given. Other words have `fields: null` and `files: []`. Images inside dictionary definitions are not copied.

To replace the example on an existing note, set `"sentence_only": true` at the top of the run file. This keeps the mapped sentence, sentence reading and furigana, sentence translation, picture, sentence audio and source. The word, its definition, word audio and card-type marker are omitted so a partial update leaves the front and card type intact. The profile is unchanged. Use the returned fields as a partial update. Omitting the key, `false` or `null` gives a normal render. Only `render` accepts `true`.

## media

`media` cuts a clip and a picture for each line it is given, or, for a reading source, gives each unit's text and picture. The media file:

| Key | Value |
|---|---|
| `schema` | `1` |
| `run_dir` | an existing folder |
| `profile` | a profile `id`, as for `mine` |
| `language` | the mining language code |
| `still_height` | the picture's height in pixels, animated or still; left out, the profile's (a still is at most 720 pixels high, never enlarged) |
| `audio_bitrate` | kbps; left out, the profile's |
| `audio_only` | `true` skips pictures for every episode and returns `picture: null` on each line. Defaults to `false`. A `reading_file` with `audio_only: true` gives `BAD_RUN_FILE`. |
| `plan_only` | see Optional cut plans |
| `episodes` | one or more episodes |

An episode:

| Key | Value |
|---|---|
| `run_id` | required |
| `video_file`, `subtitle_file` | a video episode's files, as for `mine` |
| `audio_file`, `subtitle_file` | instead, an audiobook episode's |
| `reading_file` | instead, a reading source, as for `mine` |
| `lines` | required: the lines to cut |
| `subtitle_offset` | seconds added to every subtitle time; `0` when left out |
| `audio_track_override` | 0-based audio track (0 or more), or `null` to find the mining language's track. A track the file does not have falls back to the automatic choice |

Each line is a `line_start` (a reading source: a `unit_index`) and an optional `line_expansion` and `line_skip`, chosen and merged as for `mine`. `media` needs no parse, no dictionary and no Anki, and runs any time. It takes no `cancel` file, and a signal ends it without a verdict. `media-<n>.json` lists per line its `line_start`, `start`, `end`, `unit_index`, `location`, `text`, `picture` and `audio` (paths in the run folder, `null` when that cut failed).
- **Audiobook:** the picture is the audio's embedded cover unless `audio_only` is on.
- **Reading source:** a line has its `unit_index`, `location`, `text` and `picture`, which is a manga unit's crop or a book's cover. Its `audio` is `null`, and it needs no ffmpeg. `still_height` does not apply: the picture is the card's. A unit past the source's end gives a line of `null`s but its `unit_index`. The files are `media-<n>/<k>.<ext>`, `k` being the line's place in `lines`, from 1. `still_height` and `audio_bitrate` are whole numbers of 1 or more. Without ffmpeg or ffprobe the call gives `SETUP_ERROR`. Per episode, a video that does not open gives `VIDEO_UNREADABLE`, an audio file `AUDIO_UNREADABLE`, a reading source `SOURCE_UNREADABLE`, and a subtitle that cannot be read or has no lines `SUBTITLE_UNREADABLE`.

## fetch

`fetch FETCH_FILE` downloads YouTube videos for `mine`: per episode, what Video → YouTube does before mining. Nothing goes to Anki, and it runs at any time, beside the window too.

The fetch file has `schema` (`1`), `run_dir`, `profile` and `language` as in the run file, and `episodes`:

| Key | Value |
|---|---|
| `run_id` | required |
| `youtube_url` | required: one video's link. A playlist link gives `BAD_RUN_FILE` |
| `youtube_subtitle_source` | `auto` (captions, else transcribe), `captions` (refuse a video without them) or `transcribe`; left out, the profile's |
| `youtube_align_captions` | `true` aligns downloaded captions with the audio, except YouTube's own automatic captions, which are timed from it; left out, the profile's |

Per episode it probes the video, downloads it with its subtitle into `fetch-<n>/`, transcribes or aligns, and writes `fetch-<n>.json`: `video_file`, `subtitle_file` (absolute paths), `sub_source` (`manual`, `auto` for YouTube's automatic captions, or `generated` for a transcription), `video_id`, `title`, `duration` (whole seconds), and the `episode_name_override`, `series_name_override` and `source_label_override` a YouTube run in the window sets. Mine the files with an episode that sets those three, so its cards read like the window's YouTube cards.
- Fetching a `run_id` again downloads again, into the next `fetch-<n>/`. It first removes every `fetch-<n>/` in that run folder with no `fetch-<n>.json`, so keep the json while you need its folder.
- `progress.json` stages are probing, downloading, then transcribing or aligning; a run that does neither ends at stage 2 of 3. `done` and `total` count percent while downloading and transcribing, and stay 0 while probing and aligning. A `cancel` file stops the run as for `mine`.
- `failure_is_transient` is true for a YouTube login wall, a rate limit, a locked browser cookie database and a timeout, which running again later can get past. A refused download (HTTP 403) reports false, but may work on a second try.
- Per run: `YOUTUBE_REFUSED`, `FETCH_FAILED`, `SETUP_ERROR` (the speech model a transcription needs, or yt-dlp or ffmpeg lost mid-call) and `CANCELLED`. A missing yt-dlp or ffmpeg refuses the whole call with `SETUP_ERROR`.

## Commands that make files

`extract`, `transcribe`, `video-ocr`, `retime`, `sync`, `ocr` and `assess` work as `fetch` does:
- Each file has `schema` (`1`), `run_dir`, `profile` and `language` as in the run file, and `episodes`, each with a `run_id` and the keys in its section.
- Per episode, a run writes `<command>-<n>.json` when it ends, and puts the files it makes in `<command>-<n>/` beside it. `ocr` writes beside the volume instead, and `assess` writes only its json.
- A run that fails or is cancelled writes no json, and its folder goes.
- Running a `run_id` again writes the next number; a `<command>-<n>/` with no json beside it is removed first.
- Paths in the json are absolute.
- Each run verdict carries `failure_is_transient`.
- Nothing goes to Anki and no lock is held.
- `progress.json` and `cancel` work as for `mine`; each section gives the stages.

## inspect

`inspect INSPECT_FILE` says what Anki Miner makes of each source, before any long job. The file has:
- `schema` (`1`), `language` and, optionally, `profile`;
- `run_dir`, required when a source asks for its units;
- `sources`: each `{"path": …}` (a file, a folder or a web address), with an optional `"units": true` and a `run_id`.

`result` is `{"sources": [ … ]}`, one entry per source, in order. Every key is always present:

| Key | Value |
|---|---|
| `path` | as given |
| `kind` | `book` (`.epub`, `.txt`, `.pdf`, a web article), `manga`, `subtitle`, `audio` or `video` |
| `title`, `series`, `episode` | what `mine` labels its cards with; a manga volume's `episode` is the volume |
| `cover` | a book's cover, an audio file's embedded picture, a manga volume's page images |
| `units` | how many units a reading source has; `null` for audio and video |
| `chapters` | a book's chapter map: each chapter's `title` and the `index` of its first unit; `[]` when the book names none, and for other kinds |
| `needs` | `["ocr"]` for a manga volume with no `.mokuro` yet (its `units` is 0), else `[]` |
| `warnings` | what loading the source noted (a text-only volume, an unmatched page…) |
| `duration` | seconds, for audio and video |
| `tracks` | for audio and video, each subtitle and audio stream (below) |
| `file` | the unit list's file name, or `null` |
| `error`, `message` | a source that does not load: its code and why. Every other key but `path` is then `null` |

A track has:
- `index`: the stream's index, what `extract` and `video-ocr` take;
- `position`: its place among the tracks of its kind, from 0. An audio track's is `mine`'s `audio_track_override`;
- `kind` (`subtitle` or `audio`), `codec`, `language`, `title` and `default`;
- `forced`: `null` for audio;
- `text`: `false` for an image subtitle track such as PGS or VobSub; `null` for audio.

With `"units": true`, `inspect` writes `<run_dir>/<run_id>/inspect-<n>.json`: `{"schema": 1, "run_id": …, "units": [{"index": 0, "location": "一", "text": "吾輩は猫である。"}, …]}`. `index` is `mine`'s `unit_index`, and `text` sent as `line_text` names its unit.

A source's error is one of these; the call's `ok` stays true:
- `SOURCE_UNREADABLE`: a reading source;
- `AUDIO_UNREADABLE`;
- `VIDEO_UNREADABLE`: a video file with no video in it;
- `BAD_RUN_FILE`: a file `inspect` does not read;
- `SETUP_ERROR`: an audio or video source when ffprobe is missing.

It needs no Anki and no lock, runs any time, and writes only the unit lists asked for. SIGINT or SIGTERM ends the call with `CANCELLED`.

## extract

`extract EXTRACT_FILE` copies a subtitle track out of a video, as stored, for `mine`. An episode has `video_file` and `track` (the stream `index` `inspect` lists).
- It writes `extract-<n>/<video name without its extension>.<language>.<ext>`. An ASS track stays `.ass`, SubRip `.srt` and WebVTT `.vtt`; MP4 text and other text codecs become `.srt`. Without a language tag, the name has no language part.
- `extract-<n>.json` has:
  - `subtitle_file`;
  - `language`: `null` when untagged;
  - `codec`: the track's;
  - `warning`: ffmpeg's note when the copy finished from a damaged source, which may be cut short; else `null`.
- Per run:
  - `VIDEO_UNREADABLE`: the video does not open, or the copy failed;
  - `TRACK_NOT_FOUND`: no subtitle track has that index;
  - `TRACK_NOT_TEXT`: an image track, which `video-ocr` reads;
  - `CANCELLED`.
- Without ffmpeg or ffprobe, the call gives `SETUP_ERROR`.
- `progress.json` has one stage.

## transcribe

`transcribe TRANSCRIBE_FILE` makes a subtitle from speech, as Utilities → Generate does. An episode has `video_file` or `audio_file`.
- It listens in the mining language and writes `transcribe-<n>/<file name without its extension>.srt`. `transcribe-<n>.json` has `subtitle_file` and `status`: `generated`, or `no_speech`, with `subtitle_file` `null` and no file.
- Stages: extracting, then transcribing (`done`/`total` in percent). A file transcribed before with the same model and language reuses that transcript.
- The episodes of one call share one load of the speech model, except on a Vulkan graphics card, where each file loads it.
- The call gives `SETUP_ERROR` when any of these is missing or unusable:
  - the speech model, including one that cannot transcribe the language (Cantonese needs `large-v3`);
  - ffmpeg or ffprobe.
- Per run:
  - `VIDEO_UNREADABLE` or `AUDIO_UNREADABLE`: the file does not open, or has no audio to extract;
  - `CANCELLED`.

## assess

`assess ASSESS_FILE` reports what the speech model hears in short clips, such as the audio `media` cuts for a card, to catch background music, two voices at once, a line in another language or a bad cut. An episode has `audio`: one audio or video file, or a list of them.
- Each clip is transcribed in the mining language as `transcribe` would, without its cache, and Whisper also detects the clip's language on its own.
- The episodes of one call share one load of the speech model, except on a Vulkan graphics card, where each clip loads it.
- `assess-<n>.json` has `model`, `language` (the Whisper code it listened for, such as `ja`) and `clips`, one entry per file, in order. Every key is always present:

| Key | Value |
|---|---|
| `audio_file` | the clip |
| `error`, `message` | `AUDIO_UNREADABLE` and why, for a clip whose audio could not be extracted; every key below is then `null`. Otherwise `null` |
| `engine`, `device` | `ctranslate2` on `cuda` or `cpu`, or `whisper.cpp` on `vulkan` |
| `duration` | seconds |
| `text` | the transcript: the segments `transcribe` keeps, joined by a space |
| `detected_language`, `detected_language_probability` | the language Whisper hears on its own, from the clip's first 30 seconds, and its probability |
| `language_probability` | Whisper's probability for `language` |
| `speech_ratio` | the share of the clip inside `speech` |
| `speech_level_db`, `background_level_db` | the RMS level inside and outside `speech`, in dBFS (0 is full scale, -100 silence); `null` when that side is empty |
| `speech` | where the voice detector hears speech: `[start, end]` pairs in seconds |
| `segments` | every segment Whisper produced, each with `start`, `end`, `text`, `kept`, `avg_logprob`, `no_speech_prob`, `compression_ratio` and `probability` |

- `speech_ratio`, both levels and `speech` are `null` without the voice detector: Settings → Transcription & Alignment → Silence removal installs it (`setup --ocr` installs the same runtime).
- `kept` is `false` for a segment `transcribe` drops as noise.
- With `ctranslate2`, a segment has `avg_logprob`, `no_speech_prob` and `compression_ratio`, and `probability` is `null`. With `whisper.cpp` it has only `probability`, the geometric mean of its tokens' probabilities, whose logarithm compares with `avg_logprob`.
- `no_speech_prob` is given once per 30 seconds of audio and is unreliable on `large-v3`: clear speech can score 0.98. Whisper produces no segment for audio it skips as silence, so empty `segments` with a low `speech_ratio` means no speech.
- One stage; `done`/`total` count clips.
- The call gives `SETUP_ERROR` without the speech model, ffmpeg or ffprobe.
- Per run: `CANCELLED`. A clip that cannot be read gets its row, and the run goes on.

## video-ocr

`video-ocr VIDEO_OCR_FILE` reads subtitles off the picture, as Utilities → Video OCR does. An episode's `video_file` is one of:
- a video with subtitles burned into the picture. Its optional `region` is a frame fraction, such as `{"x": 0, "y": 0.75, "w": 1, "h": 0.25}`; left out, it is the region drawn in Utilities → Video OCR;
- a video with `track`: the `index` of an image subtitle track (PGS, VobSub), as `inspect` lists it;
- a `.sup` file, or a VobSub `.idx` with its `.sub` beside it.

An image track or file is read whole. These give `BAD_RUN_FILE`:
- `region` or `track` with a `.sup` or `.idx`;
- `region` and `track` together;
- a picture episode with no `region` when the profile has none either.

Output and errors:
- It writes `video-ocr-<n>/<file name without its extension>.srt`. `video-ocr-<n>.json` has:
  - `subtitle_file`;
  - `status`: `generated`, or `no_text` with `subtitle_file` `null`;
  - `lines`: how many cues.
- One stage; `done`/`total` are percent of the video's length.
- The call gives `SETUP_ERROR` when:
  - Video OCR is not installed for the language (`setup --ocr` installs it);
  - ffmpeg or ffprobe is missing.
- Per run:
  - `VIDEO_UNREADABLE`: the video or file does not open or decode;
  - `TRACK_NOT_FOUND`;
  - `TRACK_NOT_IMAGE`: a text track, which `extract` copies;
  - `SETUP_ERROR`: the OCR engine does not start on this computer;
  - `CANCELLED`.

## retime

`retime RETIME_FILE` fits a subtitle made for another release to its video, as Utilities → Retime does. An episode has `video_file` and `subtitle_file`. An optional `reference_subtitle` is another subtitle already timed to that video, such as another language's.
- **Reference:** without `reference_subtitle`, the subtitle is fitted to the video's own dialogue text track when it has one, else to its audio.
- **Engines:** tried in turn until a fit passes Anki Miner's checks: `ffsubsync`, `alass`, `alass (single offset)`, `ffsubsync (single offset)`.
- **Output:** `retime-<n>/<subtitle file name>`, in the subtitle's own format; the original is never changed.
- **`retime-<n>.json`** has:
  - `subtitle_file`;
  - `status`: `retimed`, or `no_fit` with `subtitle_file` `null` and the reason in `message`;
  - `engine`: which one fit;
  - `offset_seconds`: the one shift, when the whole subtitle moved together; negative is earlier;
  - `framerate_scale`: ffsubsync's (`1.0` when none); `null` for alass;
  - `block_shifts_seconds`: alass's shift per block; `[]` otherwise.
- **Progress:** one stage, without a count.
- **Errors per run:**
  - `VIDEO_UNREADABLE`;
  - `SUBTITLE_UNREADABLE`: the subtitle or the reference cannot be read, or has no lines;
  - `CANCELLED`.
- **Call errors:** without ffmpeg or ffprobe, `SETUP_ERROR`.

## sync

`sync SYNC_FILE` times a book to its audiobook, as Utilities → Audiobook Sync does: the book's own sentences become the audiobook's subtitles. An episode has `book` (`.epub` or `.txt`) and `audio`: one file, or a list of chapter files in reading order.
- Each audio file gets its own subtitle, `sync-<n>/<audio file name without its extension>.srt`, timed from the start of that file. When files share a name, the later ones get `-2`, `-3`. Mine each audio file with its own subtitle.
- `sync-<n>.json` holds `files` and the report.
- `files`, one entry per audio file, in order:
  - `audio_file` and `subtitle_file`;
  - `status`: `synced`, `no_speech`, or `no_match` (speech that matched no sentence);
  - `cues`: each cue's number `n` in its file, and the `index` of its unit in the book (`inspect`'s index, `mine`'s `unit_index`).
- The report, for the book as a whole:
  - `sentence_pct`: sentences timed, out of those from the first timed to the last;
  - `audio_pct`: speech inside cues, out of all speech;
  - `grade`: by the weaker of the two; A from 90, B from 75, C from 50, else D;
  - `unheard`: the units the narrator skipped between timed ones, each `{"first": …, "last": …}`.
- `sentence_pct`, `audio_pct` and `grade` are `null` when nothing was timed. A grade of C or D usually means another edition or the wrong book.
- Stages: two per audio file, transcribing (`done`/`total` in percent) and aligning.
- The call gives `SETUP_ERROR` without the speech model, ffmpeg or ffprobe.
- Per run:
  - `SOURCE_UNREADABLE`: the book;
  - `AUDIO_UNREADABLE`: any of the audio files, checked before the first is transcribed;
  - `CANCELLED`.

## ocr

`ocr OCR_FILE` reads a manga volume with mokuro, as Utilities → Manga OCR does. An episode has `volume`: a folder of page images, a `.cbz` or a `.zip`.
- It writes `<volume>.mokuro` beside the volume. A volume that already has one is read again from its pages, and its `.mokuro` replaced. mokuro keeps its page cache in `_ocr/` there too, so a cancelled first read resumes on the next call; a cancelled read-again starts over.
- `ocr-<n>.json` has `mokuro_file`, `pages` (the pages in the `.mokuro`) and `pages_failed` (page images it could not read).
- One stage; `done`/`total` are percent of pages.
- The call gives `SETUP_ERROR` when Manga OCR is not installed for the language (`setup --ocr` installs it).
- Per run:
  - `OCR_FAILED`: mokuro failed, or wrote no `.mokuro`;
  - `SETUP_ERROR`: mokuro does not start;
  - `CANCELLED`.
- Then mine the volume, or its `.mokuro`, as a `reading_file`.

## Progress and cancelling

While a run works, `progress.json` holds `{"schema": 1, "run_id": …, "stage": 3, "stages": 5, "done": 12, "total": 26}`. For `mine`, the stages are parsing, filtering, media, definitions and cards; the other commands give theirs in their sections.

To stop a run, create an empty file named `cancel` in its folder. The run stops at its next step, reports `CANCELLED`, and Anki Miner deletes the file. Only that run stops; a call with several runs moves on to the next. A `cancel` that arrives after the run's last step leaves its result as it is; the file is still deleted.

A call starts by deleting the `progress.json` and `cancel` files an earlier call left in its runs' folders. A `cancel` file created after that for a run still waiting its turn cancels it as soon as it starts, and its result lists every word as `not_attempted`. On Linux and macOS, SIGINT or SIGTERM stops the current run and every later run in the call. Notes already added to Anki stay.

## Error codes

| Code | Where | Meaning |
|---|---|---|
| `BUSY` | call | the window is mining, or another run is working; for `settings-import` and `setup`, any open window |
| `BAD_ARGUMENTS` | call | the command line does not parse, or names an unknown language or an `--out` or `--progress` folder that does not exist; for `settings-import`, a FILE it cannot apply, a name it refuses or the active profile; for `setup`, a language the profile has never used |
| `BAD_RUN_FILE` | call | a command's file is not valid JSON or breaks the rules above |
| `PROFILE_UNREADABLE` | call | the profile does not exist or cannot be read |
| `SETUP_ERROR` | call, run | language pack, resource index, ffmpeg, deck, note type, fields or offline dictionary; for fetch, yt-dlp, ffmpeg or the speech model; for transcribe, assess and sync, the speech model; for video-ocr and ocr, their OCR engine |
| `ANKI_UNREACHABLE` | call, run | AnkiConnect does not answer, or Anki is busy syncing |
| `VIDEO_UNREADABLE` | run | the video does not open, or has no picture |
| `AUDIO_UNREADABLE` | run | the audio file does not open |
| `SOURCE_UNREADABLE` | run | a book, text, subtitle file, manga volume or web article does not load |
| `SUBTITLE_UNREADABLE` | run | the subtitle file, or the secondary one, cannot be read |
| `MINING_FAILED` | run | the run itself failed; `message` says why |
| `YOUTUBE_REFUSED` | run | fetch: a live stream, a video over the profile's length limit, an age-restricted video without cookies, or no captions with `captions` |
| `FETCH_FAILED` | run | fetch: probing, downloading or transcribing failed; see `failure_is_transient` |
| `OCR_FAILED` | run | ocr: mokuro failed on the volume |
| `TRACK_NOT_FOUND` | run | no subtitle track has that index |
| `TRACK_NOT_TEXT` | run | extract: an image track, which `video-ocr` reads |
| `TRACK_NOT_IMAGE` | run | video-ocr: a text track, which `extract` copies |
| `CANCELLED` | call, run | stopped by a `cancel` file or a signal; for `setup` and `inspect`, the whole call |
| `INTERNAL` | call, run | an unexpected error; details are in the log |

`message` carries the English text. Codes never change; new ones may be added.

## check, version, profiles, settings-export, settings-import

For mining alone, add `--mine-only` when `version` lists `mine-readiness-v1`. It runs the same live checks through `ffprobe` and returns the same `ready` decision. The four optional diagnostics are omitted from `items`. Omit the flag for a complete setup report.

`check --language CODE [--profile ID]` puts `{"ready": false, "items": [...]}` in `result`, one item per check. The items are `anki`, `deck`, `note_type`, `fields`, `dictionary`, `resources` (a dictionary, frequency list, pitch list or audio pack that needs re-importing), `language_pack`, `ffmpeg`, `ffprobe`, `yt_dlp`, `speech_model` (the model and an engine that runs it, for `fetch`, `transcribe`, `assess` and `sync`), `ocr` (Manga OCR: mokuro, and the language's text recognizer where it uses one) and `video_ocr` (Video OCR's engine and the language's models). `yt_dlp`, `speech_model`, `ocr` and `video_ocr` do not count toward `ready`: `mine` needs none of them. Each item has `name`, `ok` and `message` (null when ok). When Anki does not answer, `deck`, `note_type` and `fields` are reported as not checked.

`version` puts `{"schema": 1, "app": "3.5.0", "commands": [...], "features": [...]}` in `result`. `features` names each addition this build has (table below).

| Feature | Adds |
|---|---|
| `sentence-rules-off` | the sentence rules are off for every run; `deduplicate_sentences` and `use_i_plus_one_filter` may still be sent as `false` |
| `bold-target` | `bold_target_in_sentence` in `config` |
| `named-words-whitelisted` | every named word counts as whitelisted |
| `script-fold` | `word` also matches through the language's comparison (Chinese Simplified and Traditional, letter case) |
| `filter-names` | `filter` is `duplicate-expression` on a word the merge of words sharing one dictionary entry removed |
| `word-from-line` | a named line is the one used, and a word the episode does not produce there is made from it; `surface`, `reading` and `from_line` |
| `dry-run` | `dry_run` in the run file, the result's `dry_run` and the `ready` status |
| `render` | the `render` command, `render-<n>.json` and the `rendered` status |
| `media` | the `media` command and `media-<n>.json` |
| `media-audio-only` | `media` accepts `audio_only` to skip video frames and audiobook covers |
| `settings-import` | the `settings-import` command |
| `setup` | the `setup` command |
| `fetch` | the `fetch` command, `fetch-<n>.json`, and `check`'s `yt_dlp` and `speech_model` |
| `beside-window` | `mine` runs beside an open window that is not mining |
| `reading` | `reading_file` episodes (books, text, subtitle files, web articles), `unit_index`, and the rows' `unit_index` and `location` |
| `manga` | `reading_file` takes a manga volume, and `media` gives its crops |
| `audio-episodes` | `audio_file` episodes in `mine`, `render`, a dry run and `media` |
| `inspect` | the `inspect` command |
| `tracks` | the `extract` command |
| `transcribe` | the `transcribe` command |
| `video-ocr` | the `video-ocr` command |
| `retime` | the `retime` command |
| `sync` | the `sync` command |
| `ocr` | the `ocr` command |
| `assess` | the `assess` command and `assess-<n>.json` |
| `setup-speech-ocr` | `setup`'s `--speech-model`, `--model` and `--ocr`, and its `cancel` file |
| `card-session` | serial card calls over stdin with `--api session` |
| `check-speech-ocr` | By default `check` reports `speech_model`, and reports `ocr` and `video_ocr` |
| `mine-readiness-v1` | `check --mine-only` limits the report to requirements for mining |
| `sentence-render` | `render` accepts `sentence_only` to update the example on an existing note |
| `settings-export-no-keys` | `settings-export --no-keys` omits the AnkiConnect URL |
| `media-plan-v1` | `media` accepts `plan_only` (Optional cut plans) |
| `prepared-media-v1` | `mine` and `render` accept `prepared_media` (Optional prepared video pairs) |
| `line-skip` | `line_skip` on a word in `mine` and `render`, and on a line in `media` |

`profiles` puts `{"profiles": [{"id": "anime", "name": "Anime", "active": true}, …]}` in `result`. Before the user has created any profile, the list holds one, `default`.

If `version` lists `settings-export-no-keys`, add `--no-keys` to omit `settings.ankiconnect_url` entirely and mark the envelope with `"keys_left_out": true`. Import keeps the receiving profile's address. This only omits the AnkiConnect address. Other settings may still contain personal data.

`settings-export --language CODE --out FILE [--profile ID]` writes what the app's Export to file… writes (Manage profiles…, under This profile), with that language's deck, note type and fields.
- A language the profile has never used exports its defaults and `"configured": false`.
- As in the app's export, file paths and resource lists are left out.
- The file can be imported with Import from file… in the same place.

`settings-import FILE --language CODE (--name NAME | --profile ID)` applies FILE the way Import from file… does, and puts `{"profile": "surasura", "created": true, "invalid_fields": []}` in `result`.
- FILE is what `settings-export` writes, or a flat settings object. Keys left out keep their values; `anki_fields` and `card_type_marker_fields` merge key by key. File paths and resource lists in it are ignored, as in the app.
- `--name` adds a profile called NAME, starting as a copy of the active one. A blank name, a name already in use (ignoring case) or a 51st profile gives `BAD_ARGUMENTS`. For a name in use, `message` names the `--profile` to use, or says it is the active profile's. Before any profile exists, it first saves the current settings as `default`, as the window does; `default` stays active.
- `--profile` updates an existing profile. The active profile gives `BAD_ARGUMENTS`: settings-import never changes the settings the window uses.
- `--language` is the profile's mining language afterwards, switched the way the window's language switch does, and FILE applies to that language. A FILE whose `language` is another one gives `BAD_ARGUMENTS`.
- `invalid_fields` lists keys whose value was refused; they keep the profile's value. A subtitle filter that does not compile is listed as `subtitle_regex_filter`.
- A FILE that is not a settings object gives `BAD_ARGUMENTS`, and nothing is written.

`schema` goes up only for breaking changes. New keys can appear; ignore keys you do not know.

## setup

`setup --language CODE --progress FILE [--profile ID]` downloads what the setup wizard downloads for CODE: its language pack when it needs one, then its recommended dictionary, frequency and pitch resources. The deck and note type stay the caller's job.
- The resources are switched on for CODE in the active profile, or in `--profile`. The profile keeps its own mining language. CODE can be another language only when the profile has used it before; its resources then wait in that language's settings. Otherwise the call gives `BAD_ARGUMENTS`: make a profile for CODE with `settings-import FILE --language CODE --name NAME` (FILE may be `{}`) and pass it as `--profile`.
- A resource already installed is not downloaded again; it is switched on if the profile does not use it yet.
- While it works, FILE (its folder must exist) holds `{"schema": 1, "item": "jmdict-english", "stage": 2, "stages": 4, "done": 1048576, "total": 20971520}`. `item` is a resource `id` or `language_pack`; it is `null` and `stage` is 0 until the first item starts. `done` and `total` are bytes while downloading. While a frequency or pitch list installs they count the files or terms it reads; for a dictionary, `done` counts the entries written and `total` stays 0.
- `result`: `{"language": "ja", "profile": "default", "language_pack": {"status": "not_needed", "message": null}, "resources": [{"id": "jmdict-english", "kind": "dict", "name": "JMdict", "status": "installed", "message": null}, …]}`. `status` is `installed`, `already_installed`, `not_needed` (language pack only), `failed` (`message` says why) or `not_attempted`.
- `--speech-model` also installs what transcription needs (`transcribe`, `assess`, `sync`, and `fetch` without captions), as Settings → Transcription & Alignment would on this computer:
  - the speech engine, when the app needs it;
  - the model: `--model large-v3` (about 3 GB) or `small` (about 0.5 GB), left out the profile's. Cantonese needs `large-v3`: with `small`, the item fails and nothing downloads;
  - the part for an NVIDIA or Vulkan graphics card.
- After a successful download, `--model` becomes the profile's model.
- `--ocr` installs Manga OCR (mokuro, and the language's text recognizer where it uses one) and Video OCR (its engine and the language's models), as Utilities → Manga OCR and → Video OCR do.
- With them, `result` adds:
  - `"speech_model": {"name": "large-v3", "status": …, "message": …}`;
  - `"ocr": {"status": …, "message": …}`;
  - `"video_ocr": {"status": …, "message": …}`.
- A language without Manga or Video OCR (Hebrew, Vietnamese, Cantonese) has that item `failed`.
- While these install, `item` is `speech_model`, `ocr` or `video_ocr`. `done` and `total` count bytes while a part downloads. They stay 0 while the Whisper model downloads (it reports no size) and while mokuro installs.
- `ok` is false when an item failed; the top-level `error` stays null.
- A `cancel` file in FILE's folder stops setup, as SIGINT or SIGTERM do. setup deletes FILE and that `cancel` file when it starts.
- A stop ends the item in flight with `CANCELLED`, and that item is `not_attempted`. A download cut short resumes on the next call; what finished stays installed and switched on. The Whisper model's download cannot stop midway: a cancel takes effect when it ends.

## Differences from the proposal

This build implements the v7 proposal's "First" list, the next requests (Z-1 to Z-13) and round 2 (Z-9, Z-14 to Z-25). Where it took a request's smaller version or changed it, the bullets below say so.

- Of the "First" list it takes the full word matching (card front, then dictionary form) and the full word statuses, and the "Smaller version" of the setup codes: all six are one `SETUP_ERROR`. `profiles` is its own command.
- `filter` (v7 and Z-6) names only the merge: with every named word whitelisted and a named line made into a word (see Choosing the line), no other step after the parse can leave one `not_found`.
- Two codes were added: `BAD_ARGUMENTS` for a command line that does not parse, and `MINING_FAILED` for a run that failed inside the pipeline.
- Verdict runs and result files carry a `message` beside `error`, and result files carry a run-level `media_store_failures`.
- `check` has a `resources` item for indexes that need re-importing.
- `media_missing` covers the picture and the audio clip. Missing pronunciation audio is not reported, and media Anki failed to store is counted for the run, not per word.
- `file` is also `null` for a run its own checks refused (`SETUP_ERROR`, `ANKI_UNREACHABLE`), for a run a signal cancelled before it started, and for a run that ended with `INTERNAL`. An `INTERNAL` run can end after notes were added: check Anki before mining its words again.
- `line_start` is compared with the line starts as written in the subtitle file, not after the offset. The two differ only where a negative offset moves lines before 0. A line that then ends at or before 0 is not mined: a word named on it is `not_found`.
- `line_text` is also cleaned the way the subtitle lines are and ignores whitespace, and an empty `word` or `line_text` is refused.
- Where `line_expansion` is cut to 30 seconds, lines after the chosen one are added first.
- A word the merge removed is not made from its line (Z-2): it stays `not_found`, with `filter` naming the merge. A word made from its line without `reading` takes the reading the episode or the parser gives it, else the dictionary's when it has only one.
- `settings-import` (Z-3) has no `--whitelist` (named words are whitelisted already), and its `result` adds `invalid_fields`.
- A dry run (Z-7) is the "Smaller version": the per-word rows, without `offered`.
- `fetch` (Z-8) writes into `fetch-<n>/`, not the run folder itself, and no `secondary_subtitle_file` or `thumbnail_file`; its run verdicts add `failure_is_transient`.
- `render` (Z-10) does not copy images inside dictionary definitions.
- `media` (Z-10) files go to `media-<n>/`, not `media/`, which a `mine` removes when it ends.
- `setup` (Z-11) also takes `--profile`. CODE can differ from the profile's mining language only when the profile has used it, and `result` gives every item a `status`, not only what was installed.
- The fold that `word` matches through (Z-12) is the language's one-card-per-run comparison, so it covers letter case too.
- A reading card's Source reads `<title> @ <location>`, as Reading's cards do (Z-9). An audiobook card's picture is the file's embedded cover (Z-16).
- `mine`, `render` and `media` run verdicts also carry `failure_is_transient`.
- `sync` (Z-17) writes one subtitle per audio file, under `files`, each with its own `cues`, because a subtitle's times belong to one file. `unheard` gives `first` and `last` unit indices.
- `transcribe`, `video-ocr` and `retime` report a `status`; `retime` (Z-25) has no `ok`.
- `retime` keeps the subtitle's name and format. Without a reference, it prefers the video's own dialogue track to its audio.
- `extract` (Z-24) adds `warning`, and writes text codecs other than ASS, SubRip and WebVTT as SubRip.
- `inspect` (Z-19) also lists audio tracks, with each track's `position`.
- `inspect`'s `needs` names only `ocr`: the speech model is a computer's, not a source's, and `check` reports it.
- An `inspect` unit list needs a `run_id`. `chapters` is for books only.
- `check` and `setup` (Z-20, Z-22) report Manga OCR (`ocr`) and Video OCR (`video_ocr`) apart, as they use different engines; `--ocr` installs both.
- Long jobs count `done`/`total` in percent, not pages or audio seconds. The Whisper model's download has no byte count.
- `video-ocr` (Z-21) takes a region per episode, else the profile's. With neither, the call is refused.
- `ocr` (Z-15) reads a volume again when it already has a `.mokuro`, and resumes a cancelled first read from mokuro's page cache.

## Example (Python)

```python
import json
import pathlib
import subprocess

EXE = "anki-miner"
runs = pathlib.Path("runs")
runs.mkdir(exist_ok=True)


def api(*args):
    proc = subprocess.run([EXE, "--api", *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr)
    return json.loads(proc.stdout)


pathlib.Path("run.json").write_text(json.dumps({
    "schema": 1, "run_dir": str(runs.resolve()), "language": "ja",
    "config": {"anki_deck_name": "Mining", "min_frequency_rank": 0, "max_frequency_rank": 0},
    "episodes": [{"run_id": "ep05", "video_file": "ep05.mkv", "subtitle_file": "ep05.ja.srt",
                  "words": [{"word": "約束", "line_start": 812.3},
                            {"word": "今日", "line_start": 15.02, "line_expansion": [0, 1]},
                            {"word": "言う", "line_text": "今日こそは言うよ"}]}],
}), encoding="utf-8")
verdict = api("mine", "run.json")
run = (verdict["runs"] or [{}])[0]
if not run.get("file"):
    raise SystemExit(verdict)  # refused before mining: BUSY, SETUP_ERROR, VIDEO_UNREADABLE, …

result = json.loads((runs / "ep05" / run["file"]).read_text(encoding="utf-8"))
for word in result["words"]:
    print(word["word"], word["status"], word["note_id"])
```

### Optional cut plans

With `media-plan-v1`, set `plan_only` to `true` in a `media` request for video episodes. This resolves subtitle offsets, selected lines, expansion, audio stream and profile settings without encoding. The numbered JSON has `plans` in the order of `lines`. A null entry means use ordinary extraction. The v1 profile is a static square-pixel JPEG, quality 2, up to 720p, plus normalized mono 48 kHz MP3 at 96 or 192 kbps. Animated images, custom heights and other profiles are excluded.

Each plan includes an opaque `key`, source and FFmpeg stamps (normalized real path, device, inode, size, modification and change times in ns), the global audio `stream`, exact independent input seeks `picture` and `start` and audio `duration` in decimal seconds, video and audio filters, sample rate, codecs and bitrate. Paths are for identity only. Never execute a command from a plan.

### Optional prepared video pairs

With `prepared-media-v1` a trusted local caller may include a `prepared_media` object in a `mine` or `render` run file. Omit it for older builds, dry runs or when no pairs are available. A dry run with this field or a map larger than 64 entries is a request error. Each entry uses the opaque plan key as its name. Its value contains `picture` and `audio` as standard base64 strings and `sha256` as the lowercase hex digest of the ASCII key followed by raw JPEG then raw MP3 bytes. No filenames, programs, callbacks, extra processes or waits are accepted. The existing 8 MiB request limit still applies. Use a private, short-lived request file and never log the payload.

Anki Miner still selects the actual windows. Only matching plans and complete pairs qualify. Each file is limited to 2 MiB. Version one accepts 1280×720 JPEG and normalized mono 48 kHz MP3 matching the requested bitrate and duration within one MP3 frame. Use the same source, FFmpeg build and settings. The digest only detects accidental corruption. The caller is responsible for the media's contents. Source files are still required. Missing or invalid pairs fall through to ordinary extraction independently. A result with this option includes `prepared_hits`, the number of unique media windows restored. Ordinary duplicate, cancellation and write rules still apply.
