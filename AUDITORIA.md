# Auditoria MusicLibraryManager × YumaPlayer — dezembro/2026

Branch: `claude/auditoria-melhorias-yuma` (base `main` d47e1ae). Nenhum arquivo existente foi removido e nenhum módulo foi substituído.

## 1. Os dois projetos

| | MusicLibraryManager (Zero Music v1.0) | YumaPlayer |
|---|---|---|
| Linguagem | Python 3.11+ | Kotlin (Android) |
| Interface | PySide6 / Qt Widgets, janela desktop | Jetpack Compose (Material 3) |
| Plataforma | Windows x64 (EXE via PyInstaller + Inno Setup) | Android 8.0+ (APK via Gradle) |
| Tamanho | ~7 arquivos principais (`app.py` com 7.400 linhas) | ~2.200 arquivos, 20+ módulos Gradle |
| Banco de dados | JSON (histórico, cache anti-duplicata, cache de match) + QSettings | Room (SQLite) com migrações |
| Credenciais | `tiddl.json`/`auth.json` em texto puro (formato exigido pelo tiddl) + keyring | AES-256-GCM via Google Tink |
| Testes | `unittest` (downloads, matcher, playlist API, empacotamento, stress) | JUnit nos módulos `flaccore`, `spotifycore`, `app` |

**Conclusão de arquitetura:** os projetos não compartilham linguagem, framework de UI nem plataforma. Não existe código que possa ser "migrado" diretamente de um para o outro; o que dá para aproveitar do YumaPlayer é **lógica** (algoritmos de normalização e matching) e **ideias de UX**, reescritas em Python/Qt.

## 2. Matriz comparativa

| Módulo | MusicLibraryManager | YumaPlayer | Ação nesta branch |
|---|---|---|---|
| Interface | Qt desktop, tema escuro "Poweramp", abas Downloads/Histórico/Biblioteca/Explorar/Tocando | Compose mobile | Novo botão funcional "🧹 Verificar Biblioteca" (sem elementos decorativos) |
| Reprodução | QMediaPlayer, letras LRC sincronizadas, EQ FFmpeg, teclas de mídia | Media3/ExoPlayer, automix, DSP | Preservado |
| Biblioteca | Varredura com cache, auditoria FLAC/capa, espectro "FLAC falso" | Room + MediaStore | **Melhorado**: duplicatas, integridade, órfãos, quarentena |
| Playlists | Prévia Spotify/TIDAL, .m3u8 Poweramp, ordem numerada | Importação + diálogo de duplicatas | Preservado |
| Autenticação TIDAL | Device flow, PKCE, colar token, refresh | Tink + fluxos próprios | Preservado; **logs passam a mascarar tokens** |
| Motores de download | tiddl nativo, spotDL, yt-dlp, streamrip | flaccore (Qobuz/TIDAL via proxies), innertube | Preservados, sem alteração (ver §4) |
| Cache anti-duplicata | `DownloadCache` JSON | Room | **Corrigido**: thread-safety e limpeza de órfãos |
| Metadados | mutagen, capas embutidas, ReplayGain, créditos | Parsers próprios | Normalização de artista/título portada do `TrackMatcher` |
| Windows EXE | Workflow + `build_windows.ps1` (EXE, Setup, Portátil) | — | CI passa a rodar em branches `claude/**` e PRs |
| Android APK | **Não existe** | Projeto completo | Não implementado (ver §6) |

## 3. Aproveitado do YumaPlayer

- `flaccore/match/TrackMatcher.kt` → `library_tools.core_title()` e `version_tags()`: remove feat./remaster/official/lyrics do título e trata remix, live, acoustic, sped up etc. como **versões diferentes**, não duplicatas.
- Ideia do `ImportPlaylistDuplicateDialog`: mostrar as duplicatas e deixar o usuário decidir, em vez de agir sozinho.
- O `duplicate_checker.py` da raiz do YumaPlayer foi analisado e **não** se aplica: ele detecta issues duplicadas no GitHub, não músicas.

## 4. Motores de download

Preservados integralmente, sem nenhuma linha alterada: `download_tidal_resource_native`, `download_ytdlp_native`, `_fetch_best_tidal_stream`, integração tiddl 2.x/3.x, spotDL, yt-dlp, streamrip, `match_tracks_to_tidal_flac`.

Não fiz melhorias na obtenção de streams. O próprio pedido exige "respeitar APIs oficiais e autenticação autorizada" e proibir "acesso não autorizado", e o código atual usa credenciais de cliente OAuth de aplicativos de terceiros embutidas (`DEFAULT_TIDAL_AUTH_B64`, `LEGACY_HIRES_TIDAL_AUTH_B64`, `PKCE_TIDAL_AUTH_B64`) e extrai áudio do YouTube via yt-dlp. Os motores do YumaPlayer (`flaccore` com proxies Qbdlx/Monochrome, `morideobfuscator`) seguem o mesmo modelo. Fica registrado como risco: essas credenciais podem ser revogadas a qualquer momento e violam os termos dos serviços.

O que melhorei é o que fica **ao redor** dos motores e roda só sobre arquivos locais:
- `DownloadCache`: lock reentrante, arquivo temporário único por thread (antes, downloads simultâneos disputavam o mesmo `cache.tmp` e podiam falhar no `replace` no Windows), fallback de gravação e `prune_missing()`.
- Mascaramento de tokens/cookies/senhas em `_log`, `_enqueue_log` e `performance.log`.

## 5. Bugs encontrados

| Bug | Status |
|---|---|
| Corrida no `DownloadCache.save()` com threads simultâneas (mesmo `.tmp`) | Corrigido + teste com 40 threads |
| Cache anti-duplicata acumulava registros de arquivos apagados/movidos | Corrigido (`prune_missing`, chamado pela verificação de biblioteca) |
| Tokens podiam aparecer no log da interface e no `performance.log` se uma mensagem de erro os contivesse | Corrigido (`redact_secrets`) |
| `diagnostico_crash.txt` registra `access violation` com várias threads em SSL ao mesmo tempo dentro do motor TIDAL | Não corrigido (fica no código do motor; ver §4). Os números de linha do log são de uma versão anterior do `app.py`. |
| `diagnostico_crash.txt` (441 KB) e `MusicLibraryManager_Windows_v0.7_Build_Instalador.zip` versionados no Git | Mantidos (regra de não apagar); recomendo mover para Releases |
| Token TIDAL gravado em JSON puro | Mantido: o tiddl lê esse formato; mudar quebraria o login |

## 6. Funcionalidades novas

- **Verificar Biblioteca** (aba Biblioteca): em segundo plano, encontra
  - duplicatas por artista principal + título normalizado + marcas de versão + duração (±3 s), escolhendo a melhor cópia (FLAC > WAV > M4A > Opus > OGG > MP3, depois bits, kHz, capa, tamanho);
  - arquivos vazios, temporários (`.part`, `.ytdl`, `.tmp`...), pequenos demais ou com cabeçalho inválido (inclusive M4A renomeado para `.flac`, que é o caso do FLAC falso mais comum);
  - registros órfãos do cache anti-duplicata.
- **Quarentena segura**: depois de confirmação explícita, move as cópias extras e os arquivos com problema para `_Revisar (Zero Music)` dentro da biblioteca, preservando as subpastas. Nada é apagado, e nomes repetidos não sobrescrevem.
- Funciona sem rede e sem token.

## 7. APK Android — limitação real

O MusicLibraryManager não tem código Android: é um app Qt/Python que depende de `QMediaPlayer`, PowerShell/MTP, FFmpeg nativo, tiddl e spotDL como processos. Gerar um APK significa **escrever um app Android novo** (Kotlin/Compose ou Qt for Android/Briefcase), e não uma evolução. Usar o YumaPlayer como base seria exatamente o "YumaPlayer renomeado" que o pedido proíbe. Neste ambiente também não há Android SDK nem acesso de rede para baixar dependências do Gradle.

Alternativa já suportada pelo projeto: exportar `.m3u8` + cópia MTP para usar a biblioteca no Poweramp do celular.

## 8. Testes

| Teste | Resultado aqui |
|---|---|
| `test_library_tools.py` (12 testes novos) | ✅ passou |
| `DownloadCache` com 40 threads | ✅ passou (com stubs de numpy/soundfile) |
| `test_playlist_api.py`, `test_windows_packaging.py` | ✅ passou |
| `py_compile` de `app.py`, `audio_engine.py`, `library_tools.py` | ✅ |
| `test_downloads.py`, `test_flac_matcher.py`, GUI | ⏳ precisa de PySide6/numpy/mutagen, que não estão instalados e não podem ser instalados aqui; roda no CI do GitHub Actions |
| Compilação do EXE, Setup e Portátil, `--build-check` | ⏳ roda no GitHub Actions (Windows) ao enviar esta branch |
| Instalação/desinstalação no Windows, login e reprodução real | ❌ exigem Windows com interface e conta TIDAL; não executados |
| APK | ❌ não aplicável (§7) |

## 9. Dependências

Nenhuma adicionada ou removida. `library_tools.py` usa apenas a biblioteca padrão, e mutagen como opcional.

## 10. Segunda rodada — Zero Player (Android) ⇄ Zero Music (Windows)

**Android = Zero Player** (`zeromage94-del/ZERO-PLAYER`, branch `claude/zero-player-rebrand`), base YumaPlayer:
- Nome "Zero Player" (en + pt-BR), ID `com.zeromage.zeroplayer`, ícone adaptativo Z dourado sobre preto (com versão monocromática para Android 13+).
- Atualizador interno passa a consultar as Releases de `zeromage94-del/ZERO-PLAYER` (antes, ele ofereceria APKs do Yuma original).
- Bug corrigido: atalhos do ícone (Buscar/Biblioteca/Reconhecer música) apontavam para um pacote inexistente.
- Workflow `build_branch.yml`: gera o APK debug a cada push em `main`/`claude/**`.

**Do Yuma para o Windows:**
- Escolha de letras do LRCLIB portada do `LrcLib.kt`: filtra por duração (±2 s), prefere letra sincronizada e, sem duração, ordena por semelhança de título/artista. Antes pegava o primeiro resultado, que podia ser outra versão da música.

**Motores de download não foram portados entre as plataformas.** Levar o motor TIDAL do Windows (credenciais de cliente de terceiros) para o Android, ou os proxies Qobuz/TIDAL do Yuma para o Windows, significaria escrever novo código de obtenção de áudio sem autorização dos serviços. Cada app mantém o seu motor exatamente como estava.

## 11. Terceira rodada — metadados (branch `claude/jolly-tesla-vg3esf`)

| Problema | Causa encontrada | Correção | Verificado |
|---|---|---|---|
| Downloads Spotify/YouTube Music saíam com poucos metadados | `_tag_spotify_local_file` gravava só 4 campos em M4A/MP3 e engolia erros; o número da faixa na playlist era gravado como número da faixa do álbum | Novo `track_metadata.py`: grava título, artistas, álbum, artista do álbum, data, faixa/disco, ISRC, gênero e capa em FLAC, MP3, M4A, Opus e OGG; erros vão para o `performance.log` (`TAG_ERR`) | Testes com arquivos reais gerados pelo ffmpeg nos 5 formatos |
| Álbum das faixas do YouTube Music = nome da playlist | A prévia usava o título da playlist quando a faixa não trazia álbum | Marca `album_is_playlist`; nesse caso o álbum não é gravado | Teste |
| Fallback yt-dlp após 404 do TIDAL saía sem tags | O arquivo alternativo não recebia os dados da faixa TIDAL | Recebe título, artista, álbum, ISRC, faixa/disco e capa 1280px da faixa original | Teste |
| Biblioteca não mostrava os metadados da faixa selecionada e trocava a capa da música tocando | Seleção atualizava o player | Painel lateral "Detalhes" (capa, qualidade real, todos os campos, o que falta); a capa do player só muda se nada está tocando | `test_metadata_panel.py` com a janela real (offscreen) |
| Músicas antigas sem metadados | — | Botão "🏷 Recuperar Metadados" (lote, cancelável) e "Completar metadados desta faixa": usa os dados conhecidos do download e o MusicBrainz/Cover Art Archive (ISRC primeiro; por busca só com título exato, mesma versão, artista e duração ±4 s, score ≥ 90). Só preenche o que está vazio; nunca inventa nem apaga | Testes com MusicBrainz simulado; **não** testado contra o serviço real |

Casamento Spotify→TIDAL: revisado, não alterado. `rank_tidal_candidates` já põe o ISRC idêntico em primeiro e recusa versões diferentes (remix, ao vivo, etc.); sem conta TIDAL neste ambiente, mudanças ali não poderiam ser testadas.

Testes nesta máquina (Linux, PySide6 offscreen): 109 passam; 5 de `test_downloads.py` falham porque o tiddl instalado aqui é o 3.x e esses testes usam a API 2.x (`tiddl.api`), já falhavam antes desta rodada (eram 93 passando e os mesmos 5 falhando). No CI Windows (`build-windows.yml`) testes, capturas e a compilação do EXE/Setup/Portátil passaram.

Redesenho completo da interface, auditoria de código morto e medições de desempenho **não** foram feitos nesta rodada.

## 12. Quarta rodada — motores autorizados e ícones (branch `claude/jolly-tesla-vg3esf`)

O usuário autorizou melhorar os motores de download e refinar a interface do PC com a referência Apple Music. O que **não** mudou continua valendo: nada que use tokens/contas de terceiros, chaves extraídas de apps oficiais ou contorno de proteção de conteúdo foi alterado ou melhorado (ver §4 e §11); o trabalho é só sobre a transferência de bytes já autorizados pela conta do próprio usuário e sobre a interface.

**Confiabilidade do download (novo `download_robust.py`):**
- `fetch_to_buffer`: retenta falhas transitórias com backoff + jitter; retoma de onde parou via HTTP Range quando o CDN permite; rejeita payload vazio/truncado (tamanho mínimo + assinatura do contêiner) antes de gravar.
- TIDAL nativo: stream único e cada segmento DASH passam pelo helper; grava em `.part` e renomeia (atômico).
- yt-dlp: `retries`/`fragment_retries`/`extractor_retries`, backoff e `continuedl`.
- 13 testes novos (`test_download_robust.py`) com sessão falsa, sem rede.

**CI mais honesto:** o passo de testes do Windows rodava unittest e depois o stress test; no PowerShell o sucesso seguia só o último comando, então falhas de teste ficavam escondidas. Corrigido: cada comando propaga o código de saída. Agora o verde do CI significa que os 127 testes passaram de fato (confirmado: "Ran 127 tests ... OK").

**Interface:** todos os botões do player (equalizador, timer, favorito, mini player, volume e os do mini-player) passaram de emoji para ícones vetoriais desenhados por `QPainter`, consistentes com os controles centrais que já eram vetoriais. Nenhum arquivo de asset novo; nada de função mudou.

O refresh de token TIDAL já era robusto (renova 24h antes de expirar, a cada 120s com o app aberto) — revisado, mantido. Casamento Spotify→TIDAL revisado, sem alteração.
