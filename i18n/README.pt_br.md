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
<summary>Idioma: Português (Brasil)</summary>
<p>
<a href="../README.md">English</a> ·
<a href="README.ja.md">日本語</a> ·
<a href="README.ru.md">Русский</a> ·
<a href="README.fr.md">Français</a> ·
<a href="README.es.md">Español</a> ·
<a href="README.de.md">Deutsch</a> ·
<b>Português (Brasil)</b> ·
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
Transforme conteúdo nativo em Japonês, Chinês, Coreano e outros vinte e nove idiomas em cartões de vocabulário do Anki.
</p>

<p align="center">
Também no Android - <a href="https://github.com/0xzerolight/anki_miner_android">Anki Miner para Android</a>.
</p>

<p align="center">
Por favor, deixe uma ⭐ estrela se o Anki Miner ajudou você - isso ajuda outras pessoas a encontrá-lo :).
</p>


# <p align="center">Demonstração de Mineração</p>

![Anki Miner Showcase](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/demo.gif)

<p align="center">⬇️ <a href="https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/demo.mp4">Demonstração completa com som (MP4)</a></p>

<p align="center"><a href="https://www.youtube.com/watch?v=AsJwQhym6VM"><img src="https://i.ytimg.com/vi/AsJwQhym6VM/maxresdefault.jpg" width="560" alt="Tutorial completo do Anki Miner"></a></p>

<p align="center">▶️ <a href="https://www.youtube.com/watch?v=AsJwQhym6VM">Tutorial completo no YouTube</a></p>

### Exemplos de cartões

| ![ホント](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/ホント.gif) | ![いちゃいちゃ](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/いちゃいちゃ.gif) | ![代](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/代.gif) |
|:--:|:--:|:--:|
| ⬇️ [MP4 (som)](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/ホント.mp4) | ⬇️ [MP4 (som)](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/いちゃいちゃ.mp4) | ⬇️ [MP4 (som)](https://raw.githubusercontent.com/0xzerolight/anki_miner/main/gifs/代.mp4) |

## Instalação

### Requisitos

- **Anki** com o complemento [AnkiConnect](https://ankiweb.net/shared/info/2055492159) (código `2055492159`)
- **ffmpeg** + **libmpv** (apenas para pré-visualização de vídeo) - necessário somente quando instalado via pip/pipx ou a partir do código-fonte.

Faça o download para sua plataforma na [versão mais recente](https://github.com/0xzerolight/anki_miner/releases/latest):

| Plataforma | Download |
|----------|----------|
| Windows | `AnkiMiner-*-Setup.exe` |
| macOS (Apple Silicon) | `AnkiMiner-*-macOS-arm64.dmg` |
| macOS (Intel) | `AnkiMiner-*-macOS-x86_64.dmg` ¹ |
| Linux (Debian/Ubuntu) | `anki-miner_*_amd64.deb` |
| Linux (outro) | `AnkiMiner-*-Linux-x86_64.AppImage` |

¹ Sem capturas AVIF, OCR de vídeo nem remoção de silêncio nas legendas geradas.

<details>
<summary><strong>Notas de primeira execução (compilações não assinadas)</strong></summary>

- **macOS**: abra o `.dmg`, arraste o **AnkiMiner** para **Aplicativos** e abra-o. A primeira execução é bloqueada porque o aplicativo não é autenticado pela Apple: feche a caixa de diálogo, abra o aplicativo de novo e escolha **Abrir Mesmo Assim** (também em **Ajustes do Sistema** -> **Privacidade e Segurança**). Somente na primeira vez.
- **AppImage do Linux**: torne o arquivo executável antes de abri-lo - `chmod +x AnkiMiner-*.AppImage`, ou **Propriedades** -> **Permitir execução** no gerenciador de arquivos.
- **Windows SmartScreen**: **Mais informações** -> **Executar assim mesmo**.
- **Falso positivo do Windows Defender**: restaure pelo **Histórico de proteção** ou [reporte à Microsoft](https://www.microsoft.com/en-us/wdsi/filesubmission).

</details>

<details>
<summary><strong>Instalar via PyPI (Python 3.11+)</strong></summary>

```bash
pipx install anki-miner   # or: pip install anki-miner
anki_miner_gui
```

Japonês, indonésio e hebraico não precisam de nada extra. Para minerar outro idioma, adicione o engine (motor) dele:

```bash
pipx install "anki-miner[languages]"   # all; or one of [zh], [ko], [yue], [en], [ca], [de], [pt], [fr], [es], [it], [nl], [nb], [ro], [el], [fi], [hu], [hr], [sv], [pl], [lt], [da], [ru], [uk], [sl], [tr], [th], [vi]
```

Árabe e persa não têm extra. Os dados deles, e os modelos spaCy dos idiomas europeus, são baixados dentro do app em Configurações -> Idioma de Mineração, onde os downloads acima obtêm tudo.

</details>

<details>
<summary><strong>Instalar a partir do código-fonte</strong></summary>

```bash
git clone https://github.com/0xzerolight/anki_miner.git
cd anki_miner
pip install -e .
anki_miner_gui
```

Para a configuração completa de desenvolvimento, veja [CONTRIBUTING.md](../CONTRIBUTING.md).

</details>

## Abas

- **Vídeo** - minere um único par de vídeo/legenda, uma pasta inteira, URLs do YouTube ou do Bilibili, ou uma série inteira em um único baralho ordenado por frequência.
- **Audiobooks** - minere audiobooks, podcasts, rádio, músicas (áudio + legenda/transcrição).
- **Leitura** - minere mangás (mokuro), livros (`.epub`, `.txt`, `.pdf`; um livro único ou uma pasta inteira), arquivos de legenda avulsos, texto copiado e colado ou artigos da web, ou um baralho de frases que já esteja no Anki.
- **Análise e Dados** - histórico de mineração, classificações de dificuldade, marcos.
- **Utilitários** - gerar legendas (Whisper local), reajustar o tempo de legendas (ffsubsync/alass), condensar mídia em áudio só com diálogos, baixar vídeo/áudio/legendas de qualquer site compatível com yt-dlp, copiar a parte que vale a pena aprender de um baralho pronto para um novo, preencher de forma retroativa campos em cartões existentes, aplicar OCR em imagens de páginas de mangá gerando arquivos .mokuro (mokuro), sincronizar um audiolivro com o texto do livro (Sinc. audiolivro), ler legendas gravadas na imagem (OCR de Vídeo), salvar as faixas de um vídeo, verificar o quanto você já sabe (Legibilidade), e uniformizar o volume dos cartões.
- **Configurações** - tudo configurável.

## Outros Recursos

- Idiomas de mineração - Japonês, Chinês, Coreano, Inglês, Catalão, Alemão, Português, Francês, Espanhol, Italiano, Holandês, Norueguês (Bokmål), Romeno, Grego, Finlandês, Húngaro, Croata, Sueco, Polonês, Lituano, Dinamarquês, Turco, Indonésio, Russo, Árabe, Tailandês, Persa, Esloveno, Ucraniano, Vietnamita, Cantonês e Hebraico, podem ser alternados em Configurações. Todos os idiomas, exceto o Japonês, baixam o engine dentro do próprio aplicativo; o Indonésio e o Hebraico não precisam de nenhum.
- Seletor de Palavras - revise cada palavra antes de os cartões serem criados, com a cena, a página do mangá e a entrada do dicionário lado a lado.
- Desfazer uma execução - exclua as notas que uma execução acabou de criar, direto da caixa de diálogo de resultados.
- Filtragem extensa: i+1, palavras com ranking de frequência, blacklist, regex, lista de palavras predefinidas e muito mais.
- Importação de dicionários offline (Yomitan, StarDict, CSV) - definições, acento tonal (pitch accent), frequência - conectados em sequência por prioridade.
- Múltiplas listas de frequência conectadas em sequência por prioridade.
- Áudio da palavra nos cartões vindo de pacotes de áudio locais, JapanesePod101, Google TTS ou Microsoft Edge TTS.
- Áudio da frase nos cartões de leitura vindo do Google Translate TTS, ou do Naver Papago para japonês e coreano (desativado por padrão).
- Estilização de glossário por dicionário, no estilo Yomitan.
- Pré-visualização de vídeo embutida com libmpv - reproduza a cena de uma palavra durante a seleção, ou ajuste o tempo da legenda com reprodução em tempo real.
- Capturas de tela animadas (veja os exemplos de cartões acima).
- Perfis de configurações - salve perfis com nomes e alterne entre eles pelas abas.
- Completar cartões - adicione aos cartões que você já criou as definições, a frequência, o acento tonal, as leituras e o áudio da palavra que estiverem faltando, ou atualize o estilo deles (Utilitários → Completar cartões).

<details>
<summary><strong>Temas Inclusos (29)</strong></summary>

- **Ayu** - Light, Mirage, Dark
- **Catppuccin** - Latte (light); Frappé, Macchiato, Mocha (dark)
- **Dracula** - Dracula, Alucard
- **Everforest** - Light, Dark
- **GitHub** - Light; Dark, Dark Dimmed
- **Gruvbox** - Light Medium, Dark Medium
- **Kanagawa** - Lotus (light), Wave (dark)
- **Rosé Pine** - Dawn (light); Main, Moon (dark)
- **Solarized** - Light, Dark
- **Standalone** - Light, Dark, Sakura, Nord, One Dark, Tokyo Night

Licenças dos temas: [LICENSE-THEMES.md](../LICENSE-THEMES.md). 
Quer sugerir outro tema? Abra uma GitHub Issue.

</details>

<details>
<summary><strong>Como Funciona</strong></summary>

1. **Leia as legendas** e divida o texto em palavras individuais.
2. **Filtre** as palavras do conteúdo que você ainda não conhece - opcionalmente revisando a lista você mesmo no Seletor de Palavras.
3. **Pegue uma captura de tela e um clipe de áudio** do vídeo para cada linha.
4. **Encontre definições** nos seus dicionários offline configurados.
5. **Envie os cartões finalizados para o Anki.**

</details>

## Recomendação de Recursos

Dicionários e listas de frequência para cada idioma de mineração, com links de download: [RESOURCES.md](../RESOURCES.md). O Assistente de Configuração inicial oferece o conjunto certo de ferramentas para o seu idioma de mineração.

## Contribuindo

Contribuições de qualquer tipo são bem-vindas.
Se você quiser apoiar o projeto, compartilhe-o com outras pessoas que possam se beneficiar dele.

- Novo por aqui? Comece com [CONTRIBUTING.md](../CONTRIBUTING.md).
- Visão geral da arquitetura: [ARCHITECTURE.md](../ARCHITECTURE.md).
- Código de Conduta: [CODE_OF_CONDUCT.md](../CODE_OF_CONDUCT.md).
- Segurança: [SECURITY.md](../SECURITY.md).

Relatar bugs e pedidos de recursos -> [Issues](https://github.com/0xzerolight/anki_miner/issues).
Perguntas gerais e discussões -> [Discussões](https://github.com/0xzerolight/anki_miner/discussions) ou [Discord](https://discord.com/invite/aDtQyZzUVP).

## Agradecimentos Especiais

Agradecimentos sinceros às pessoas que fizeram contribuições excepcionais ao projeto:

- ★ **[StyraxBenzoin](https://github.com/StyraxBenzoin)** - Sugestões de recursos brilhantes, testes de novos lançamentos, construção de comunidade.
- ★ **[rob-olvr](https://github.com/rob-olvr)** - Excelentes sugestões de recursos, construção de comunidade e moderação no Discord.

Veja [CONTRIBUTORS.md](../CONTRIBUTORS.md) para todos que fizeram algum tipo de contribuição ao projeto.


## Licença

GNU General Public License v3.0. Veja [LICENSE](../LICENSE).
