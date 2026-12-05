"""Ferramentas de saúde da biblioteca local do Zero Music / MusicLibraryManager.

Tudo aqui trabalha apenas com arquivos que já estão no disco do usuário:
- normalização de títulos e artistas (lógica adaptada do TrackMatcher do YumaPlayer);
- detecção de duplicatas sensível a versões (remix, live, acoustic...);
- detecção de arquivos incompletos/corrompidos e restos de download;
- limpeza de registros órfãos do cache anti-duplicata;
- quarentena segura (move para uma pasta de revisão, nunca apaga);
- mascaramento de tokens/credenciais em linhas de log.

Não depende de PySide6; mutagen é opcional (usado só para ler tags/duração).
"""
from __future__ import annotations

import re
import shutil
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

AUDIO_EXTS = frozenset({'.flac', '.m4a', '.opus', '.mp3', '.ogg', '.wav'})
LOSSLESS_EXTS = frozenset({'.flac', '.wav'})
PARTIAL_EXTS = frozenset({'.part', '.tmp', '.temp', '.ytdl', '.crdownload', '.download'})
QUARANTINE_DIRNAME = '_Revisar (Zero Music)'

# Ordem de preferência ao escolher a melhor cópia de uma duplicata.
_FORMAT_RANK = {'.flac': 50, '.wav': 40, '.m4a': 30, '.opus': 25, '.ogg': 20, '.mp3': 15}

# Palavras que distinguem versões diferentes da mesma música (portado do YumaPlayer TrackMatcher),
# mais remaster/deluxe/explicit/clean: versões diferentes nunca contam como duplicata.
VERSION_WORDS = (
    'remix', 'live', 'acoustic', 'instrumental', 'karaoke', 'sped up', 'slowed', 'nightcore',
    'demo', 'cover', 'edit', 'mix', 'version', 'unplugged', 'orchestral', 'piano',
    'remaster', 'remastered', 'deluxe', 'explicit', 'clean', 'mono', 'stereo', 'ao vivo', 'acústico', 'acustico',
)
_VERSION_CANON = {'remastered': 'remaster', 'ao vivo': 'live', 'acústico': 'acoustic', 'acustico': 'acoustic'}
_VERSION_PATTERNS = tuple((w, re.compile(r'\b' + re.escape(w) + r'\b')) for w in VERSION_WORDS)
_STOP_WORDS = frozenset({'the', 'and', 'e', 'a', 'o'})

_FEAT_PAREN = re.compile(r'[(\[](?:feat|ft|with|prod)\.?\s[^)\]]*[)\]]', re.I)
_NOISE_DASH = re.compile(r'\s[-–]\s.*\b(?:remaster(?:ed)?|official|video|audio|lyrics?|visuali[sz]er|mv)\b.*$', re.I)
_NOISE_PAREN = re.compile(r'[(\[][^)\]]*\b(?:remaster(?:ed)?|official|video|audio|lyrics?|visuali[sz]er|mv|explicit|clean)\b[^)\]]*[)\]]', re.I)
_FEAT_TAIL = re.compile(r'\b(?:feat|ft)\.?\s.*$', re.I)
_ARTIST_SPLIT = re.compile(r'\s*(?:,|;|&|\bx\b|\bvs\.?\b|\band\b|\be\b|\b(?:feat|ft|featuring|with)\.?)\s*', re.I)


def _fold(text: str) -> str:
    s = unicodedata.normalize('NFKD', str(text or '')).casefold()
    return ''.join(c for c in s if not unicodedata.combining(c))


def _words(text: str) -> list[str]:
    return [w for w in re.split(r'[^\w]+', _fold(text)) if w and w not in _STOP_WORDS]


def core_title(title: str) -> str:
    """Título sem feat./remaster/official/etc. — mesma ideia do TrackMatcher.core do YumaPlayer."""
    t = _fold(title)
    t = _FEAT_PAREN.sub(' ', t)
    t = _NOISE_DASH.sub(' ', t)
    t = _NOISE_PAREN.sub(' ', t)
    t = _FEAT_TAIL.sub(' ', t)
    return ' '.join(_words(t))


def version_tags(title: str) -> frozenset[str]:
    """Marcas de versão presentes no título (remix, live, remaster, deluxe...).

    Versões diferentes nunca são duplicatas: "Song" e "Song (Remastered 2011)" ficam separadas.
    """
    raw = str(title or '').casefold()
    return frozenset(_VERSION_CANON.get(w, w) for w, pat in _VERSION_PATTERNS if pat.search(raw))


def split_artists(artist: str) -> list[str]:
    """'A feat. B & C' -> ['A', 'B', 'C'] preservando a grafia original."""
    parts = [p.strip() for p in _ARTIST_SPLIT.split(str(artist or '')) if p and p.strip()]
    seen: set[str] = set()
    out: list[str] = []
    for p in parts:
        k = _fold(p)
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def normalize_artist(artist: str) -> str:
    """Chave canônica do artista principal ('The Strokes' == 'Strokes, The' == 'the strokes')."""
    first = (split_artists(artist) or [''])[0]
    m = re.match(r'^(.*),\s*the$', first.strip(), re.I)
    if m:
        first = m.group(1)
    return ' '.join(_words(first))


@dataclass
class TrackEntry:
    path: Path
    title: str = ''
    artist: str = ''
    album: str = ''
    duration: float = 0.0
    size: int = 0
    bits: int = 0
    sample_rate: int = 0
    has_cover: bool = False
    isrc: str = ''

    @property
    def lossless(self) -> bool:
        return self.path.suffix.lower() in LOSSLESS_EXTS

    def quality_text(self) -> str:
        fmt = self.path.suffix.lower().lstrip('.').upper()
        if self.bits and self.sample_rate:
            return f'{fmt} {self.bits}-bit / {self.sample_rate / 1000:g} kHz'
        return fmt

    @property
    def quality_rank(self) -> tuple:
        return (_FORMAT_RANK.get(self.path.suffix.lower(), 0), self.bits, self.sample_rate,
                1 if self.has_cover else 0, self.size)

    def dedupe_key(self) -> tuple[str, str, frozenset[str]]:
        title = self.title or _title_from_filename(self.path)
        artist = self.artist or _artist_from_filename(self.path)
        return normalize_artist(artist), core_title(title), version_tags(title)


@dataclass
class DuplicateGroup:
    keep: TrackEntry
    extras: list[TrackEntry] = field(default_factory=list)

    @property
    def all(self) -> list[TrackEntry]:
        return [self.keep, *self.extras]


def _title_from_filename(p: Path) -> str:
    stem = re.sub(r'^\d{1,3}\s*[-.]\s*', '', p.stem)
    return stem.split(' - ', 1)[1] if ' - ' in stem else stem


def _artist_from_filename(p: Path) -> str:
    stem = re.sub(r'^\d{1,3}\s*[-.]\s*', '', p.stem)
    if ' - ' in stem:
        return stem.split(' - ', 1)[0]
    return p.parent.parent.name if p.parent.parent != p.parent else ''


def read_entry(path: Path) -> TrackEntry:
    """Lê tags/duração com mutagen quando disponível; nunca levanta exceção."""
    path = Path(path)
    e = TrackEntry(path=path)
    try:
        e.size = path.stat().st_size
    except OSError:
        return e
    try:
        from mutagen import File as MutagenFile  # import tardio: opcional
        mf = MutagenFile(path, easy=True)
        if mf is not None:
            tags = mf.tags or {}
            e.title = str((tags.get('title') or [''])[0])
            e.artist = str((tags.get('artist') or tags.get('albumartist') or [''])[0])
            e.album = str((tags.get('album') or [''])[0])
            e.isrc = str((tags.get('isrc') or [''])[0] or '').strip().upper()
            info = getattr(mf, 'info', None)
            e.duration = float(getattr(info, 'length', 0) or 0)
            e.bits = int(getattr(info, 'bits_per_sample', 0) or 0)
            e.sample_rate = int(getattr(info, 'sample_rate', 0) or 0)
            pics = getattr(mf, 'pictures', None)
            if pics is None:
                raw = MutagenFile(path)
                pics = getattr(raw, 'pictures', None) or []
                rtags = getattr(raw, 'tags', None)
                if not e.isrc and rtags is not None and hasattr(rtags, 'get'):
                    for k in ('----:com.apple.iTunes:ISRC', 'TSRC'):
                        v = rtags.get(k)
                        if v:
                            v0 = v[0] if isinstance(v, list) else v
                            v0 = v0.decode('utf-8', 'ignore') if isinstance(v0, bytes) else str(getattr(v0, 'text', [v0])[0])
                            e.isrc = v0.strip().upper()
                            break
                if not pics and rtags is not None:
                    keys = list(rtags.keys()) if hasattr(rtags, 'keys') else []
                    e.has_cover = any(str(k).startswith(('APIC', 'covr', 'metadata_block_picture')) for k in keys)
            e.has_cover = e.has_cover or bool(pics)
    except Exception:
        pass
    return e


def find_duplicate_groups(entries: Iterable[TrackEntry], duration_tolerance: float = 3.0) -> list[DuplicateGroup]:
    """Agrupa cópias da mesma faixa. Remix/live/etc. ficam separados; durações muito diferentes também."""
    buckets: dict[tuple, list[TrackEntry]] = {}
    for e in entries:
        artist, title, tags = e.dedupe_key()
        if not title:
            continue
        buckets.setdefault((artist, title, tags), []).append(e)

    groups: list[DuplicateGroup] = []
    for items in buckets.values():
        if len(items) < 2:
            continue
        # Sub-agrupa por duração (quando conhecida) para não juntar faixas homônimas diferentes.
        clusters: list[list[TrackEntry]] = []
        for e in sorted(items, key=lambda x: x.duration):
            for cl in clusters:
                ref = cl[0].duration
                if not ref or not e.duration or abs(ref - e.duration) <= duration_tolerance:
                    cl.append(e)
                    break
            else:
                clusters.append([e])
        for cl in clusters:
            if len(cl) < 2:
                continue
            ranked = sorted(cl, key=lambda x: x.quality_rank, reverse=True)
            groups.append(DuplicateGroup(keep=ranked[0], extras=ranked[1:]))
    groups.sort(key=lambda g: str(g.keep.path).casefold())
    return groups


def file_problem(path: Path) -> str:
    """Descreve o problema de um arquivo ('' se parecer íntegro). Só lê o cabeçalho."""
    path = Path(path)
    suf = path.suffix.lower()
    if suf in PARTIAL_EXTS:
        return 'download incompleto (arquivo temporário)'
    try:
        size = path.stat().st_size
    except OSError:
        return 'inacessível'
    if size == 0:
        return 'arquivo vazio (0 bytes)'
    if suf not in AUDIO_EXTS:
        return ''
    if size < 16 * 1024:
        return 'arquivo pequeno demais para ser áudio válido'
    try:
        with path.open('rb') as fh:
            head = fh.read(4096)
    except OSError:
        return 'não foi possível ler'
    if suf == '.flac':
        off = 0
        if head[:3] == b'ID3' and len(head) >= 10:  # FLAC com ID3 na frente (comum após conversões)
            off = 10 + ((head[6] & 0x7F) << 21 | (head[7] & 0x7F) << 14 | (head[8] & 0x7F) << 7 | (head[9] & 0x7F))
            try:
                with path.open('rb') as fh:
                    fh.seek(off)
                    head = fh.read(4)
            except OSError:
                return 'não foi possível ler'
            off = 0
        if head[off:off + 4] != b'fLaC':
            return 'cabeçalho FLAC inválido (pode ser M4A renomeado ou arquivo corrompido)'
    elif suf == '.m4a':
        if b'ftyp' not in head[:64]:
            return 'cabeçalho M4A inválido'
    elif suf in ('.ogg', '.opus'):
        if head[:4] != b'OggS':
            return 'cabeçalho Ogg inválido'
    elif suf == '.wav':
        if head[:4] != b'RIFF':
            return 'cabeçalho WAV inválido'
    elif suf == '.mp3':
        if not (head[:3] == b'ID3' or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0)):
            return 'cabeçalho MP3 inválido'
    return ''


def iter_library_files(root: Path, max_files: int = 50000) -> Iterable[Path]:
    root = Path(root)
    count = 0
    for p in root.rglob('*'):
        if QUARANTINE_DIRNAME in p.parts:
            continue
        if not p.is_file() or p.name.startswith('.'):
            continue
        if p.suffix.lower() in AUDIO_EXTS or p.suffix.lower() in PARTIAL_EXTS:
            yield p
            count += 1
            if count >= max_files:
                return


@dataclass
class LibraryReport:
    root: Path
    scanned: int = 0
    duplicates: list[DuplicateGroup] = field(default_factory=list)
    problems: list[tuple[Path, str]] = field(default_factory=list)
    orphan_cache_keys: list[str] = field(default_factory=list)

    @property
    def duplicate_extra_count(self) -> int:
        return sum(len(g.extras) for g in self.duplicates)

    def summary(self) -> str:
        return (f'{self.scanned} arquivo(s) analisado(s) • {len(self.duplicates)} grupo(s) de duplicatas '
                f'({self.duplicate_extra_count} cópia(s) extra) • {len(self.problems)} arquivo(s) com problema • '
                f'{len(self.orphan_cache_keys)} registro(s) órfão(s) no cache')

    def to_text(self) -> str:
        lines = [f'Relatório da biblioteca: {self.root}', self.summary(), '']
        if self.duplicates:
            lines.append('== Duplicatas (mantida = melhor qualidade) ==')
            for g in self.duplicates:
                lines.append(f'✔ manter: {g.keep.path}')
                for x in g.extras:
                    lines.append(f'   ✖ extra: {x.path}')
            lines.append('')
        if self.problems:
            lines.append('== Arquivos com problema ==')
            for p, why in self.problems:
                lines.append(f'⚠ {p} — {why}')
            lines.append('')
        if self.orphan_cache_keys:
            lines.append(f'== {len(self.orphan_cache_keys)} registro(s) do cache apontam para arquivos inexistentes ==')
        return '\n'.join(lines)


def analyze_library(root: Path, cache_data: dict[str, str] | None = None, max_files: int = 50000,
                    reader=read_entry) -> LibraryReport:
    rep = LibraryReport(root=Path(root))
    entries: list[TrackEntry] = []
    for p in iter_library_files(rep.root, max_files=max_files):
        rep.scanned += 1
        why = file_problem(p)
        if why:
            rep.problems.append((p, why))
            continue
        entries.append(reader(p))
    rep.duplicates = find_duplicate_groups(entries)
    if cache_data:
        rep.orphan_cache_keys = orphan_cache_keys(cache_data)
    return rep


def orphan_cache_keys(cache_data: dict[str, str]) -> list[str]:
    out = []
    for k, v in cache_data.items():
        try:
            p = Path(v)
            if not p.is_file() or p.stat().st_size == 0:
                out.append(k)
        except (OSError, ValueError):
            out.append(k)
    return out


def quarantine_files(paths: Iterable[Path], root: Path) -> tuple[list[tuple[Path, Path]], list[tuple[Path, str]]]:
    """Move arquivos para <root>/_Revisar (Zero Music)/..., preservando subpastas. Nunca apaga nada."""
    root = Path(root)
    qdir = root / QUARANTINE_DIRNAME
    moved: list[tuple[Path, Path]] = []
    failed: list[tuple[Path, str]] = []
    for src in paths:
        src = Path(src)
        try:
            rel = src.resolve().relative_to(root.resolve())
        except ValueError:
            failed.append((src, 'fora da pasta da biblioteca'))
            continue
        dest = qdir / rel
        n = 1
        while dest.exists():
            dest = dest.with_name(f'{dest.stem} ({n}){dest.suffix}')
            n += 1
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dest))
            moved.append((src, dest))
        except OSError as exc:
            failed.append((src, str(exc)))
    return moved, failed


_SECRET_PATTERNS = (
    re.compile(r'(?i)\b(access_token|refresh_token|id_token|client_secret|token|password|senha|cookie|authorization)'
               r'(["\']?\s*[=:]\s*["\']?)(?:Bearer\s+)?([^\s"\'&,;]{8,})'),
    re.compile(r'(?i)\b(Bearer)(\s+)([A-Za-z0-9._~+/=-]{12,})'),
    re.compile(r'()()\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}'),  # JWT solto
)


def redact_secrets(text: str) -> str:
    """Mascara tokens, cookies e senhas antes de exibir/gravar logs."""
    s = str(text)
    if not s:
        return s
    for pat in _SECRET_PATTERNS:
        s = pat.sub(lambda m: f'{m.group(1)}{m.group(2)}***' if m.group(1) else '***', s)
    return s


def _similarity(a: str, b: str) -> float:
    """Similaridade simples 0..1 (igual / contém / Levenshtein normalizado) — como no LrcLib do YumaPlayer."""
    s1, s2 = _fold(a).strip(), _fold(b).strip()
    if s1 == s2:
        return 1.0
    if not s1 or not s2:
        return 0.0
    if s1 in s2 or s2 in s1:
        return 0.8
    prev = list(range(len(s2) + 1))
    for i, c1 in enumerate(s1, 1):
        cur = [i]
        for j, c2 in enumerate(s2, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (c1 != c2)))
        prev = cur
    return 1.0 - prev[-1] / max(len(s1), len(s2))


def pick_best_lrclib_lyrics(rows: list, title: str, artist: str, duration_s: int = 0,
                            max_delta_s: int = 2) -> str:
    """Escolhe a letra certa entre resultados do LRCLIB (lógica portada do LrcLib.kt do YumaPlayer).

    - com duração conhecida: só aceita resultados a até ±2 s e pega o mais próximo;
    - sem duração: ordena por letra sincronizada + semelhança de título/artista;
    - sempre prefere letra sincronizada (LRC) à letra simples.
    """
    usable = [r for r in rows if isinstance(r, dict)
              and (str(r.get('syncedLyrics') or '').strip() or str(r.get('plainLyrics') or '').strip())]
    if not usable:
        return ''
    if duration_s and duration_s > 0:
        def delta(r):
            try:
                return abs(float(r.get('duration') or 0) - duration_s)
            except (TypeError, ValueError):
                return 1e9
        usable = sorted((r for r in usable if delta(r) <= max_delta_s), key=delta)
    else:
        def score(r):
            sc = 1.0 if str(r.get('syncedLyrics') or '').strip() else 0.0
            sc += 0.25 if str(r.get('plainLyrics') or '').strip() else 0.0
            return sc + (_similarity(title, str(r.get('trackName') or r.get('name') or ''))
                         + _similarity(artist, str(r.get('artistName') or ''))) / 2.0
        usable = sorted(usable, key=score, reverse=True)
    for r in usable:
        synced = str(r.get('syncedLyrics') or '').strip()
        if synced:
            return synced
    for r in usable:
        plain = str(r.get('plainLyrics') or '').strip()
        if plain:
            return plain
    return ''


# ---------------------------------------------------------------------------
# Deduplicação antes do download
# ---------------------------------------------------------------------------

def requested_bits(track_quality: str, user_quality: str) -> int:
    """Bits que o download realmente traria: 24 (Hi-Res), 16 (CD) ou 0 (com perdas)."""
    tq = str(track_quality or '').upper()
    uq = str(user_quality or '').lower()
    if uq in ('normal', 'mp3_watch', 'm4a_raw', 'opus_raw', 'mp3_320', 'lossy'):
        return 0
    if uq == 'max' and 'HI_RES' in tq:
        return 24
    if tq in ('HIGH', 'LOW'):
        return 0
    return 16


def existing_is_adequate(existing: TrackEntry, want_bits: int) -> bool:
    """Arquivo local já serve? FLAC igual ou melhor que o pedido nunca é baixado de novo.

    Um arquivo com perdas não serve quando o pedido é lossless (vira "upgrade disponível").
    """
    if want_bits <= 0:
        return True
    if not existing.lossless:
        return False
    if existing.bits:
        return existing.bits >= want_bits
    return want_bits <= 16


def _track_field(tr: dict, *names, default=''):
    for n in names:
        v = tr.get(n)
        if v not in (None, ''):
            return v
    return default


class LibraryIndex:
    """Índice incremental da biblioteca local (cache JSON por caminho+tamanho+data).

    Encontra uma faixa por ISRC ou por artista principal + título normalizado + marcas de versão
    + duração (±3 s), considerando acentos, maiúsculas, espaços, "feat." e "The".
    """

    def __init__(self, cache_path: Path | None = None, reader=read_entry):
        self.cache_path = Path(cache_path) if cache_path else None
        self.reader = reader
        self.entries: dict[str, TrackEntry] = {}
        self._by_isrc: dict[str, list[TrackEntry]] = {}
        self._by_key: dict[tuple, list[TrackEntry]] = {}
        self._stamps: dict[str, tuple[int, int]] = {}
        self._load_cache()

    def _load_cache(self) -> None:
        if not self.cache_path or not self.cache_path.is_file():
            return
        try:
            import json
            data = json.loads(self.cache_path.read_text(encoding='utf-8'))
            for p_str, rec in (data.get('files') or {}).items():
                e = TrackEntry(path=Path(p_str), title=rec.get('t', ''), artist=rec.get('a', ''), album=rec.get('al', ''),
                               duration=float(rec.get('d') or 0), size=int(rec.get('s') or 0), bits=int(rec.get('b') or 0),
                               sample_rate=int(rec.get('r') or 0), has_cover=bool(rec.get('c')), isrc=rec.get('i', ''))
                self.entries[p_str] = e
                self._stamps[p_str] = (int(rec.get('s') or 0), int(rec.get('m') or 0))
        except Exception:
            self.entries.clear()
            self._stamps.clear()

    def save(self) -> None:
        if not self.cache_path:
            return
        import json
        files = {}
        for p_str, e in self.entries.items():
            size, mtime = self._stamps.get(p_str, (e.size, 0))
            files[p_str] = {'t': e.title, 'a': e.artist, 'al': e.album, 'd': round(e.duration, 2), 's': size, 'm': mtime,
                            'b': e.bits, 'r': e.sample_rate, 'c': int(e.has_cover), 'i': e.isrc}
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_path.with_suffix('.tmp')
        tmp.write_text(json.dumps({'v': 1, 'files': files}, ensure_ascii=False), encoding='utf-8')
        tmp.replace(self.cache_path)

    def refresh(self, roots: Iterable[Path], max_files: int = 50000) -> dict:
        """Escaneia só o que mudou: novos e alterados são lidos, removidos saem do índice."""
        seen: set[str] = set()
        added = changed = 0
        for root in roots:
            root = Path(root)
            if not root.is_dir():
                continue
            for p in iter_library_files(root, max_files=max_files):
                if p.suffix.lower() not in AUDIO_EXTS:
                    continue
                p_str = str(p)
                if p_str in seen:
                    continue
                seen.add(p_str)
                try:
                    st = p.stat()
                except OSError:
                    continue
                stamp = (int(st.st_size), int(st.st_mtime))
                if self._stamps.get(p_str) == stamp and p_str in self.entries:
                    continue
                if p_str in self.entries:
                    changed += 1
                else:
                    added += 1
                if file_problem(p):
                    self.entries.pop(p_str, None)
                    self._stamps.pop(p_str, None)
                    continue
                self.entries[p_str] = self.reader(p)
                self._stamps[p_str] = stamp
        removed = [k for k in self.entries if k not in seen]
        for k in removed:
            self.entries.pop(k, None)
            self._stamps.pop(k, None)
        self._rebuild()
        return {'files': len(self.entries), 'added': added, 'changed': changed, 'removed': len(removed)}

    def _rebuild(self) -> None:
        self._by_isrc.clear()
        self._by_key.clear()
        for e in self.entries.values():
            if e.isrc:
                self._by_isrc.setdefault(e.isrc.upper(), []).append(e)
            self._by_key.setdefault(e.dedupe_key(), []).append(e)

    def find(self, title: str, artist: str, duration_s: float = 0, isrc: str = '') -> TrackEntry | None:
        """Melhor cópia local da mesma gravação e da mesma versão, ou None."""
        cands: list[TrackEntry] = []
        isrc = str(isrc or '').strip().upper()
        if isrc and isrc in self._by_isrc:
            cands = [e for e in self._by_isrc[isrc] if e.dedupe_key()[2] == version_tags(title)]
        if not cands:
            key = (normalize_artist(artist), core_title(title), version_tags(title))
            if key[1]:
                cands = list(self._by_key.get(key, []))
                if not cands and key[0]:
                    # Artista participante como principal ("A feat. B" x "B, A") — mesma faixa
                    for a in split_artists(artist)[1:]:
                        cands = list(self._by_key.get((normalize_artist(a), key[1], key[2]), []))
                        if cands:
                            break
            if duration_s:
                cands = [e for e in cands if not e.duration or abs(e.duration - float(duration_s)) <= 3.0]
        if not cands:
            return None
        return sorted(cands, key=lambda e: e.quality_rank, reverse=True)[0]


@dataclass
class DedupeDecision:
    index: int
    track: dict
    existing: TrackEntry | None
    action: str  # 'download' | 'skip' | 'upgrade'


def plan_downloads(tracks: list[dict], index: LibraryIndex, user_quality: str) -> list[DedupeDecision]:
    """Decide, faixa a faixa e na ordem da playlist, o que baixar, pular ou oferecer como upgrade."""
    out: list[DedupeDecision] = []
    for i, tr in enumerate(tracks):
        title = str(_track_field(tr, 'title', 'name'))
        artist = str(_track_field(tr, 'artist', 'artists'))
        if isinstance(tr.get('artists'), list) and not tr.get('artist'):
            artist = ', '.join(str(a.get('name') if isinstance(a, dict) else a) for a in tr['artists'])
        dur = _track_field(tr, 'duration_s', 'duration', default=0) or 0
        try:
            dur = float(dur)
            if dur > 10000:  # milissegundos
                dur /= 1000
        except (TypeError, ValueError):
            dur = 0
        ex = index.find(title, artist, dur, str(_track_field(tr, 'isrc')))
        if ex is None:
            out.append(DedupeDecision(i, tr, None, 'download'))
        elif existing_is_adequate(ex, requested_bits(str(_track_field(tr, 'quality')), user_quality)):
            out.append(DedupeDecision(i, tr, ex, 'skip'))
        else:
            out.append(DedupeDecision(i, tr, ex, 'upgrade'))
    return out
