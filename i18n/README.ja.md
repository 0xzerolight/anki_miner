<!-- i18n-source: README.md sha256:e1684e8f959ebb1d -->

<h1 align="center">
  <img src="https://raw.githubusercontent.com/0xzerolight/anki_miner/main/anki_miner/gui/resources/icons/anki_miner.svg" height="76" align="absmiddle" alt=""> Anki Miner
</h1>

<p align="center">
<a href="https://pypi.org/project/anki-miner/"><img src="https://img.shields.io/pypi/v/anki-miner.svg" alt="PyPI version"></a>
<a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11+-blue.svg" alt="Python 3.11+"></a>
<a href="https://www.gnu.org/licenses/gpl-3.0"><img src="https://img.shields.io/badge/License-GPLv3-blue.svg" alt="License: GPL v3"></a>
<a href="https://github.com/0xzerolight/anki_miner/releases/latest"><img src="https://img.shields.io/github/downloads/0xzerolight/anki_miner/total.svg" alt="GitHub downloads"></a>
<a href="https://github.com/0xzerolight/anki_miner/stargazers"><img src="https://img.shields.io/github/stars/0xzerolight/anki_miner?style=social" alt="GitHub stars"></a>
<a href="https://discord.com/invite/aDtQyZzUVP"><img src="https://img.shields.io/discord/1517634859110240326?logo=discord&logoColor=white&label=Discord&color=5865F2" alt="Discord community"></a>
<a href="https://awesome-japanese.japantv.app/?utm_source=badge"><img src="https://awesome-japanese.japantv.app/assets/badge.svg" alt="Featured on Awesome Japanese"></a>
</p>

<!-- i18n-nav:start -->
<div align="center">
<details>
<summary>言語：日本語</summary>
<p>
<a href="../README.md">English</a> ·
<b>日本語</b> ·
<a href="README.ru.md">Русский</a> ·
<a href="README.fr.md">Français</a> ·
<a href="README.es.md">Español</a> ·
<a href="README.de.md">Deutsch</a> ·
<a href="README.pt_br.md">Português (Brasil)</a> ·
<a href="README.id.md">Bahasa Indonesia</a> ·
<a href="README.vi.md">Tiếng Việt</a> ·
<a href="README.zh_cn.md">简体中文</a> ·
<a href="README.zh_tw.md">繁體中文</a> ·
<a href="README.it.md">Italiano</a> ·
<a href="README.ar.md">العربية</a> ·
<a href="README.yue.md">粵語</a> ·
<a href="README.sl.md">Slovenščina</a> ·
<a href="README.ko.md">한국어</a> ·
<a href="README.pt_pt.md">Português (Portugal)</a> ·
<a href="README.nl.md">Nederlands</a> ·
<a href="README.th.md">ไทย</a> ·
<a href="README.he.md">עברית</a> ·
<a href="README.fa.md">فارسی</a> ·
<a href="README.ca.md">Català</a> ·
<a href="README.nb.md">Norsk bokmål</a> ·
<a href="README.sv.md">Svenska</a> ·
<a href="README.da.md">Dansk</a> ·
<a href="README.pl.md">Polski</a> ·
<a href="README.uk.md">Українська</a> ·
<a href="README.hr.md">Hrvatski</a> ·
<a href="README.lt.md">Lietuvių</a> ·
<a href="README.fi.md">Suomi</a> ·
<a href="README.hu.md">Magyar</a> ·
<a href="README.el.md">Ελληνικά</a> ·
<a href="README.ro.md">Română</a> ·
<a href="README.tr.md">Türkçe</a>
</p>
</details>
</div>
<!-- i18n-nav:end -->

<p align="center">
日本語・中国語・韓国語と他29言語のネイティブコンテンツを Anki の語彙カードに変換します。
</p>

<p align="center">
Android にも対応 - <a href="https://github.com/0xzerolight/anki_miner_android">Anki Miner for Android</a>。
</p>

<p align="center">
Anki Miner が役に立ったら ⭐ スターをお願いします - 他の人が見つけやすくなります :)。
</p>


# <p align="center">マイニングのデモ</p>

![Anki Miner Showcase](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/demo.gif)

<p align="center">⬇️ <a href="https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/demo.mp4">音声付きのフルデモ（MP4）</a></p>

<p align="center"><a href="https://www.youtube.com/watch?v=AsJwQhym6VM"><img src="https://i.ytimg.com/vi/AsJwQhym6VM/maxresdefault.jpg" width="560" alt="Anki Miner のフルチュートリアル"></a></p>

<p align="center">▶️ <a href="https://www.youtube.com/watch?v=AsJwQhym6VM">YouTube のフルチュートリアル</a></p>

### カードの例

| ![ホント](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/ホント.gif) | ![いちゃいちゃ](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/いちゃいちゃ.gif) | ![代](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/代.gif) |
|:--:|:--:|:--:|
| ⬇️ [MP4（音声付き）](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/ホント.mp4) | ⬇️ [MP4（音声付き）](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/いちゃいちゃ.mp4) | ⬇️ [MP4（音声付き）](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/代.mp4) |

## インストール

### 動作要件

- **Anki** と [AnkiConnect](https://ankiweb.net/shared/info/2055492159) アドオン（コード `2055492159`）
- **ffmpeg** + **libmpv**（動画プレビューのみ）- pip/pipx またはソースからインストールする場合にのみ必要です。

お使いのプラットフォーム向けのダウンロードは[最新リリース](https://github.com/0xzerolight/anki_miner/releases/latest)から入手してください:

| プラットフォーム | ダウンロード |
|----------|----------|
| Windows | `AnkiMiner-*-Setup.exe` |
| macOS（Apple Silicon） | `AnkiMiner-*-macOS-arm64.dmg` |
| macOS（Intel） | `AnkiMiner-*-macOS-x86_64.dmg` ¹ |
| Linux（Debian/Ubuntu） | `anki-miner_*_amd64.deb` |
| Linux（その他） | `AnkiMiner-*-Linux-x86_64.AppImage` |

¹ AVIF スクリーンショット、動画 OCR、生成字幕の無音除去は非対応。

<details>
<summary><strong>初回起動時の注意（未署名ビルド）</strong></summary>

- **macOS**: `.dmg` を開き、**AnkiMiner** を**アプリケーション**にドラッグしてから起動してください。公証されていないため初回起動はブロックされます。ダイアログを閉じ、もう一度アプリを開いて**このまま開く**を選びます（**システム設定** -> **プライバシーとセキュリティ**からも可能）。初回のみです。
- **Linux AppImage**: 実行する前に実行権限を付与してください - `chmod +x AnkiMiner-*.AppImage`、またはファイルマネージャーの**プロパティ** -> **実行を許可する**。
- **Windows SmartScreen**: **詳細情報** -> **実行**。
- **Windows Defender の誤検知**: **保護の履歴** から復元するか、[Microsoft に報告](https://www.microsoft.com/en-us/wdsi/filesubmission)してください。

</details>

<details>
<summary><strong>PyPI からインストール（Python 3.11+）</strong></summary>

```bash
pipx install anki-miner   # or: pip install anki-miner
anki_miner_gui
```

日本語・インドネシア語・ヘブライ語は追加不要です。ほかの言語をマイニングする場合は、その言語のエンジンを追加してください:

```bash
pipx install "anki-miner[languages]"   # all; or one of [zh], [ko], [yue], [en], [ca], [de], [pt], [fr], [es], [it], [nl], [nb], [ro], [el], [fi], [hu], [hr], [sv], [pl], [lt], [da], [ru], [uk], [sl], [tr], [th], [vi]
```

アラビア語とペルシア語には extra がありません。これらのデータと欧州の言語の spaCy モデルは、設定 -> マイニング言語からアプリ内でダウンロードされます。上記のダウンロード版もそこですべて取得します。

</details>

<details>
<summary><strong>ソースからインストール</strong></summary>

```bash
git clone https://github.com/0xzerolight/anki_miner.git
cd anki_miner
pip install -e .
anki_miner_gui
```

開発環境の完全なセットアップは [CONTRIBUTING.md](../CONTRIBUTING.md) を参照してください。

</details>

## タブ

- **動画** - 単一の動画/字幕のペア、バッチフォルダ、YouTube や Bilibili の URL をマイニングしたり、シリーズ全体を頻度順に並んだ 1 つのデッキにまとめたりします。
- **オーディオブック** - オーディオブック、ポッドキャスト、ラジオ、楽曲（音声 + 字幕/文字起こしのペア）をマイニングします。
- **読み** - 漫画（mokuro）、小説（`.epub`、`.txt`、`.pdf`。1 冊でもフォルダ全体でも可）、単体の字幕ファイル、貼り付けたテキストや Web 記事、すでに Anki にある例文デッキをマイニングします。
- **分析** - マイニング履歴、難易度ランキング、マイルストーン。
- **ユーティリティ** - 字幕の生成（ローカル Whisper）、字幕のタイミング調整（ffsubsync/alass）、メディアをセリフだけの音声に凝縮、yt-dlp が対応するあらゆるサイトから動画・音声・字幕をダウンロード、既製デッキの学ぶ価値がある部分を新しいデッキにコピー、既存カードのフィールドの補完、漫画のページ画像を OCR して .mokuro ファイルに変換（mokuro）、オーディオブックを本のテキストに合わせてタイミング付け（オーディオブック同期）、焼き付けられた字幕の読み取り（動画 OCR）、動画のトラックの保存、すでにどれだけ知っているかの確認（読みやすさ）、カードの音量の均一化。
- **設定** - 設定できるものすべて。

## その他の機能

- マイニング言語 - 日本語・中国語・韓国語・英語・カタルーニャ語・ドイツ語・ポルトガル語・フランス語・スペイン語・イタリア語・オランダ語・ノルウェー語（ブークモール）・ルーマニア語・ギリシャ語・フィンランド語・ハンガリー語・クロアチア語・スウェーデン語・ポーランド語・リトアニア語・デンマーク語・トルコ語・インドネシア語・ロシア語・アラビア語・タイ語・ペルシャ語・スロベニア語・ウクライナ語・ベトナム語・広東語・ヘブライ語。設定で切り替えます。日本語以外の言語はエンジンをアプリ内でダウンロードします（インドネシア語とヘブライ語は不要）。
- 単語キュレーター - カードが作られる前に候補の単語をすべて確認できます。シーン、漫画のページ、辞書項目を並べて表示します。
- 実行の取り消し - 実行が作成したばかりのノートを、結果ダイアログからそのまま削除できます。
- 豊富なフィルタリング: i+1、頻度ランクの範囲、ブラックリスト、正規表現、単語セットなど。
- オフライン辞書のインポート（Yomitan、StarDict、CSV） - 語義、ピッチアクセント、頻度 - 優先順位で連鎖します。
- 複数の頻度リストを優先順位で連鎖できます。
- ローカルの音声パック、JapanesePod101、Google TTS、Microsoft Edge TTS からカードに単語の音声を付けられます。
- 「読み」のカードには Google 翻訳 TTS、または日本語と韓国語なら Naver Papago の例文音声を付けられます（既定ではオフ）。
- 辞書ごとの語義スタイル設定（Yomitan 風）。
- 埋め込み libmpv による動画プレビュー - キュレーション中に単語のシーンを再生したり、再生を見ながら字幕のタイミングを微調整したりできます。
- アニメーションするスクリーンショット（上のカードの例を参照）。
- 設定プロファイル - 名前を付けた設定を保存し、ヘッダーから切り替えられます。
- カードの一括補完 - すでに作成済みのカードに足りない語義・頻度・ピッチアクセント・読み・単語の音声を補ったり、カードのスタイルを更新したりします（ユーティリティ → カードの一括補完）。

<details>
<summary><strong>組み込みテーマ（29 種類）</strong></summary>

- **Ayu** - Light、Mirage、Dark
- **Catppuccin** - Latte（ライト）; Frappé、Macchiato、Mocha（ダーク）
- **Dracula** - Dracula、Alucard
- **Everforest** - Light、Dark
- **GitHub** - Light; Dark、Dark Dimmed
- **Gruvbox** - Light Medium、Dark Medium
- **Kanagawa** - Lotus（ライト）、Wave（ダーク）
- **Rosé Pine** - Dawn（ライト）; Main、Moon（ダーク）
- **Solarized** - Light、Dark
- **Standalone** - Light、Dark、Sakura、Nord、One Dark、Tokyo Night

テーマのライセンス: [LICENSE-THEMES.md](../LICENSE-THEMES.md). 
別のテーマを追加してほしいですか？ GitHub Issue で提案してください。

</details>

<details>
<summary><strong>仕組み</strong></summary>

1. **字幕を読み込み**、テキストを個々の単語に分割します。
2. まだ知らない内容語だけに**フィルタリング**します。必要なら単語キュレーターで自分でリストを確認できます。
3. 各行について、動画から**スクリーンショットと音声クリップを取得**します。
4. 設定したオフライン辞書で**語義を検索**します。
5. **完成したカードを Anki に送信します。**

</details>

## 推奨リソース

マイニング言語ごとの辞書と頻度リスト、そのダウンロードリンクは [RESOURCES.md](../RESOURCES.md) にあります。セットアップウィザードがマイニング言語に応じた組み合わせを提示します。

## 貢献

どのような形の貢献も歓迎します。
プロジェクトを応援したい方は、役に立ちそうな人に共有してください。

- はじめての方は [CONTRIBUTING.md](../CONTRIBUTING.md) から。
- アーキテクチャの概要: [ARCHITECTURE.md](../ARCHITECTURE.md)。
- 行動規範: [CODE_OF_CONDUCT.md](../CODE_OF_CONDUCT.md)。
- セキュリティ: [SECURITY.md](../SECURITY.md)。

バグ報告と機能リクエスト -> [Issues](https://github.com/0xzerolight/anki_miner/issues)。
一般的な質問や議論 -> [Discussions](https://github.com/0xzerolight/anki_miner/discussions) または [Discord](https://discord.com/invite/aDtQyZzUVP)。

## 特別な感謝

プロジェクトに格別な貢献をしてくださった方々に心から感謝します:

- ★ **[StyraxBenzoin](https://github.com/StyraxBenzoin)** - 素晴らしい機能の提案、新リリースのテスト、コミュニティづくり。
- ★ **[rob-olvr](https://github.com/rob-olvr)** - 優れた機能の提案、Discord でのコミュニティづくりとモデレーション。

プロジェクトに何らかの貢献をしてくださったすべての方は [CONTRIBUTORS.md](../CONTRIBUTORS.md) をご覧ください。


## ライセンス

GNU General Public License v3.0。[LICENSE](../LICENSE) を参照してください。
