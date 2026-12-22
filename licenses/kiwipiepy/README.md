# kiwipiepy

Anki Miner uses kiwipiepy (Kiwi) as the Korean morphological analyser.
The pinned version of kiwipiepy and its model is licensed Apache-2.0 (0.23 and
earlier were LGPL-3.0); the full licence text is in `LICENSE.txt`,
upstream's attribution notice in `NOTICE` and the source pointer in
`SOURCES.txt`.

The release artifact ships no kiwipiepy at all. The engine and its model are
excluded from the PyInstaller graph and arrive instead as a language pack the
application downloads on demand: unmodified PyPI artifacts, verified against
SHA-256 digests pinned in `anki_miner/languages/ko/pack.py` and extracted to
`~/.anki_miner/language_packs/ko/`. This notice ships with the application
regardless, because the application is what delivers the engine to the user.
