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
<summary>語言：繁體中文</summary>
<p>
<a href="../README.md">English</a> ·
<a href="README.ja.md">日本語</a> ·
<a href="README.ru.md">Русский</a> ·
<a href="README.fr.md">Français</a> ·
<a href="README.es.md">Español</a> ·
<a href="README.de.md">Deutsch</a> ·
<a href="README.pt_br.md">Português (Brasil)</a> ·
<a href="README.id.md">Bahasa Indonesia</a> ·
<a href="README.vi.md">Tiếng Việt</a> ·
<a href="README.zh_cn.md">简体中文</a> ·
<b>繁體中文</b> ·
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
把日文、中文、韓文與另外二十九種語言的原生內容變成 Anki 單字卡片。
</p>

<p align="center">
Android 上也能用 - <a href="https://github.com/0xzerolight/anki_miner_android">Anki Miner for Android</a>。
</p>

<p align="center">
如果 Anki Miner 對你有幫助，請留下一顆 ⭐ 星星 - 這能讓更多人找到它 :)。
</p>


# <p align="center">採集示範</p>

![Anki Miner Showcase](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/demo.gif)

<p align="center">⬇️ <a href="https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/demo.mp4">含聲音的完整示範（MP4）</a></p>

<p align="center"><a href="https://www.youtube.com/watch?v=AsJwQhym6VM"><img src="https://i.ytimg.com/vi/AsJwQhym6VM/maxresdefault.jpg" width="560" alt="Anki Miner 完整教學"></a></p>

<p align="center">▶️ <a href="https://www.youtube.com/watch?v=AsJwQhym6VM">YouTube 完整教學</a></p>

### 卡片範例

| ![ホント](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/ホント.gif) | ![いちゃいちゃ](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/いちゃいちゃ.gif) | ![代](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/代.gif) |
|:--:|:--:|:--:|
| ⬇️ [MP4（含聲音）](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/ホント.mp4) | ⬇️ [MP4（含聲音）](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/いちゃいちゃ.mp4) | ⬇️ [MP4（含聲音）](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/代.mp4) |

## 安裝

### 需求

- **Anki** 並安裝 [AnkiConnect](https://ankiweb.net/shared/info/2055492159) 附加元件（代碼 `2055492159`）
- **ffmpeg** + **libmpv**（僅影片預覽需要） - 只有透過 pip/pipx 或原始碼安裝時才需要。

請從[最新發行版本](https://github.com/0xzerolight/anki_miner/releases/latest)下載適用你平台的檔案：

| 平台 | 下載檔案 |
|----------|----------|
| Windows | `AnkiMiner-*-Setup.exe` |
| macOS（Apple Silicon） | `AnkiMiner-*-macOS-arm64.dmg` |
| macOS（Intel） | `AnkiMiner-*-macOS-x86_64.dmg` ¹ |
| Linux（Debian/Ubuntu） | `anki-miner_*_amd64.deb` |
| Linux（其他） | `AnkiMiner-*-Linux-x86_64.AppImage` |

¹ 不含 AVIF 截圖和影片 OCR，也不含生成字幕的靜音移除。

<details>
<summary><strong>首次執行注意事項（未簽章版本）</strong></summary>

- **macOS**：開啟 `.dmg`，將 **AnkiMiner** 拖曳到**應用程式**，然後啟動。由於應用程式未經公證，首次啟動會被封鎖：關閉對話框，再次開啟應用程式，選擇**仍要打開**（也可在**系統設定** -> **隱私權與安全性**中操作）。只需一次。
- **Linux AppImage**：執行前請先賦予執行權限 - `chmod +x AnkiMiner-*.AppImage`，或在檔案管理員中選擇**內容** -> **允許執行**。
- **Windows SmartScreen**：**其他資訊** -> **仍要執行**。
- **Windows Defender 誤判**：從**保護歷程記錄**還原，或[回報給 Microsoft](https://www.microsoft.com/en-us/wdsi/filesubmission)。

</details>

<details>
<summary><strong>從 PyPI 安裝（Python 3.11+）</strong></summary>

```bash
pipx install anki-miner   # or: pip install anki-miner
anki_miner_gui
```

日語、印尼語和希伯來語不需額外安裝。要採集其他語言，請加裝對應的引擎:

```bash
pipx install "anki-miner[languages]"   # all; or one of [zh], [ko], [yue], [en], [ca], [de], [pt], [fr], [es], [it], [nl], [nb], [ro], [el], [fi], [hu], [hr], [sv], [pl], [lt], [da], [ru], [uk], [sl], [tr], [th], [vi]
```

阿拉伯語和波斯語沒有 extra。它們的資料以及歐洲語言的 spaCy 模型會在應用程式內從設定 -> 採集語言下載，上面的下載版也在那裡取得全部內容。

</details>

<details>
<summary><strong>從原始碼安裝</strong></summary>

```bash
git clone https://github.com/0xzerolight/anki_miner.git
cd anki_miner
pip install -e .
anki_miner_gui
```

完整的開發環境設定請見 [CONTRIBUTING.md](../CONTRIBUTING.md)。

</details>

## 分頁

- **影片** - 採集單一影片／字幕組合、批次資料夾、YouTube 或嗶哩嗶哩網址，或把整部影集採集成一個依頻率排序的牌組。
- **有聲書** - 採集有聲書、Podcast、廣播、歌曲（音訊 + 字幕／逐字稿組合）。
- **閱讀** - 採集漫畫（mokuro）、小說（`.epub`、`.txt`、`.pdf`；單本書或整個資料夾）、獨立字幕檔、貼上的文字或網頁文章，或 Anki 中已有的句子牌組。
- **分析** - 採集歷史、難度排名、里程碑。
- **實用工具** - 生成字幕（本機 Whisper）、重新校時字幕（ffsubsync/alass）、把媒體濃縮成只有對話的音訊、從 yt-dlp 支援的任何網站下載影片/音訊/字幕、把現成牌組中值得學的部分複製到新牌組、為既有卡片補齊欄位、把漫畫頁面圖片 OCR 成 .mokuro 檔案（mokuro）、讓有聲書對齊書本文字（有聲書同步）、讀取硬字幕（影片 OCR）、儲存影片的軌道、查看自己已經會多少（可讀性），以及統一卡片的音量。
- **設定** - 所有可調整的項目。

## 其他功能

- 採集語言 - 日文、中文、韓文、英文、加泰隆尼亞文、德文、葡萄牙文、法文、西班牙文、義大利文、荷蘭文、挪威文（書面挪威文）、羅馬尼亞文、希臘文、芬蘭文、匈牙利文、克羅埃西亞文、瑞典文、波蘭文、立陶宛文、丹麥文、土耳其文、印尼文、俄文、阿拉伯文、泰文、波斯文、斯洛維尼亞文、烏克蘭文、越南文、粵語與希伯來文，可在設定中切換。除日文外，各語言的引擎都會在程式內下載；印尼文與希伯來文不需要。
- 單字整理工具 - 在製作卡片前逐一檢視每個候選單字，並排顯示它的場景、漫畫頁面與字典條目。
- 復原一次執行 - 直接在結果對話框中刪除該次執行剛建立的筆記。
- 完整的篩選機制：i+1、頻率排名區間、黑名單、正規表示式、單字集等等。
- 離線字典匯入（Yomitan、StarDict、CSV） - 釋義、高低音調、頻率 - 依優先順序串接。
- 多份頻率清單依優先順序串接。
- 卡片上的單字音訊，來源可為本機音訊包、JapanesePod101、Google TTS 或 Microsoft Edge TTS。
- 閱讀卡片上的句子音訊，來源可為 Google Translate TTS，日文與韓文也可用 Naver Papago（預設關閉）。
- 各字典獨立的釋義樣式，Yomitan 風格。
- 內嵌的 libmpv 影片預覽 - 整理單字時播放該單字的場景，或在即時播放中微調字幕時間。
- 動態螢幕截圖（見上方的卡片範例）。
- 設定檔 - 儲存具名設定組合，並從標題列切換。
- 卡片欄位回填 - 為已製作的卡片補上缺少的釋義、頻率、高低音調、讀音與單字音訊，或更新卡片樣式（實用工具 → 卡片欄位回填）。

<details>
<summary><strong>內建主題（29 種）</strong></summary>

- **Ayu** - Light、Mirage、Dark
- **Catppuccin** - Latte（淺色）；Frappé、Macchiato、Mocha（深色）
- **Dracula** - Dracula、Alucard
- **Everforest** - Light、Dark
- **GitHub** - Light；Dark、Dark Dimmed
- **Gruvbox** - Light Medium、Dark Medium
- **Kanagawa** - Lotus（淺色）、Wave（深色）
- **Rosé Pine** - Dawn（淺色）；Main、Moon（深色）
- **Solarized** - Light、Dark
- **Standalone** - Light、Dark、Sakura、Nord、One Dark、Tokyo Night

主題授權：[LICENSE-THEMES.md](../LICENSE-THEMES.md)。 
想新增其他主題？請在 GitHub Issue 中提出建議。

</details>

<details>
<summary><strong>運作方式</strong></summary>

1. **讀取字幕**並把文字切分成一個個單字。
2. **篩選**出你還不認識的實詞 - 也可以自己在單字整理工具中檢視清單。
3. 為每一行**擷取螢幕截圖與音訊片段**。
4. 在你設定的離線字典中**查詢釋義**。
5. **把完成的卡片送到 Anki。**

</details>

## 推薦資源

各採集語言的辭典、詞頻清單及下載連結見 [RESOURCES.md](../RESOURCES.md)。設定精靈會依你的採集語言推薦對應的組合。

## 參與貢獻

歡迎任何形式的貢獻。
如果你想支持這個專案，請把它分享給可能用得上的人。

- 第一次來？請從 [CONTRIBUTING.md](../CONTRIBUTING.md) 開始。
- 架構概覽：[ARCHITECTURE.md](../ARCHITECTURE.md)。
- 行為準則：[CODE_OF_CONDUCT.md](../CODE_OF_CONDUCT.md)。
- 安全性：[SECURITY.md](../SECURITY.md)。

錯誤回報與功能請求 -> [Issues](https://github.com/0xzerolight/anki_miner/issues)。
一般問題與討論 -> [Discussions](https://github.com/0xzerolight/anki_miner/discussions) 或 [Discord](https://discord.com/invite/aDtQyZzUVP)。

## 特別感謝

誠摯感謝為本專案做出卓越貢獻的人：

- ★ **[StyraxBenzoin](https://github.com/StyraxBenzoin)** - 出色的功能建議、新版本測試、社群經營。
- ★ **[rob-olvr](https://github.com/rob-olvr)** - 優秀的功能建議、Discord 上的社群經營與管理。

所有曾以任何形式貢獻本專案的人請見 [CONTRIBUTORS.md](../CONTRIBUTORS.md)。


## 授權

GNU General Public License v3.0。見 [LICENSE](../LICENSE)。
