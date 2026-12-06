"""Motor de letras do Zero Music — lógica portada do YumaPlayer, sem dependência de Qt.

Origem no YumaPlayer (referência, GPL-3.0):
- app/.../lyrics/parsing/LrcParser.kt  -> parse_lyrics(): vários timestamps por linha, frações de
  2 ou 3 dígitos, tags de metadados, créditos de compositores ([au:], "Written by"), LRC
  "enhanced" com tempo por palavra (<mm:ss.xx>), lacunas instrumentais (>= 5 s viram "♪").
- designsystem/.../lyrics/YumaLyricsStyle.kt (TimingTokens) -> LINE_LEAD_MS, DRIFT_SNAP_MS, DRIFT_FACTOR.
- designsystem/.../lyrics/YumaLyricsClock.kt -> LyricsClock: relógio suave entre as atualizações do
  player, com correção de deriva e ajuste manual de sincronização (offset).

Extras do Zero Music: tag [offset:] do padrão LRC, cache local de letras e offset salvo por música.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

# TimingTokens do YumaPlayer
LINE_LEAD_MS = 115            # lineOffsetMs: a linha acende um pouco antes do canto
DRIFT_SNAP_MS = 250           # driftSnapThresholdMs: acima disso o relógio pula para a posição real
DRIFT_FACTOR = 0.5            # driftCorrectionFactor
INSTRUMENTAL_GAP_MS = 5000    # INSTRUMENTAL_GAP_THRESHOLD_MS
INSTRUMENTAL_INTRO_MS = 1000  # INSTRUMENTAL_INTRO_START_MS
INSTRUMENTAL_OUTRO_TAIL_MS = 2500  # INSTRUMENTAL_OUTRO_VOCAL_TAIL_MS
INSTRUMENTAL_MARK = '♪'

_TIME = re.compile(r'\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]')
_LINE = re.compile(r'^((?:\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\]\s*)+)(.*)$')
_META = re.compile(r'^\[([A-Za-z]+):(.*)\]$')
_WORD_TIME = re.compile(r'<(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?>')
_INVISIBLE = re.compile('[​‌‍⁠­﻿]')
_SONGWRITER_KEYS = {'by', 'au', 'wr', 'lyricist', 'composer', 'songwriter', 'songwriters'}
_SONGWRITER_PREFIXES = ('written by', 'lyrics by', 'composed by', 'letra', 'composição', 'composicao')


def _ms(mins: str, secs: str, frac: str | None) -> int:
    f = frac or '0'
    if len(f) == 1:
        fms = int(f) * 100
    elif len(f) == 2:
        fms = int(f) * 10
    else:
        fms = int(f[:3])
    return (int(mins) * 60 + int(secs)) * 1000 + fms


@dataclass
class Word:
    text: str
    start_ms: int


@dataclass
class LyricLine:
    time_ms: int                 # -1 = letra sem sincronia
    text: str
    words: list[Word] = field(default_factory=list)
    instrumental: bool = False


@dataclass
class Lyrics:
    lines: list[LyricLine] = field(default_factory=list)
    synced: bool = False
    word_synced: bool = False
    offset_ms: int = 0           # tag [offset:] do arquivo (positivo = letra adiantada)
    songwriters: list[str] = field(default_factory=list)
    meta: dict[str, str] = field(default_factory=dict)

    @property
    def times(self) -> list[int]:
        return [ln.time_ms for ln in self.lines]

    def plain_text(self) -> str:
        return '\n'.join(ln.text for ln in self.lines if not ln.instrumental)


def _split_writers(value: str) -> list[str]:
    return [p.strip() for p in re.split(r'[,/、&]', value) if p.strip()]


def parse_lyrics(raw: str, duration_ms: int = 0) -> Lyrics:
    """Interpreta LRC (simples ou enhanced) ou texto puro."""
    out = Lyrics()
    if not raw or not str(raw).strip():
        return out
    text = _INVISIBLE.sub('', str(raw)).replace(' ', ' ').replace('\r\n', '\n').replace('\r', '\n')
    synced: list[LyricLine] = []
    plain: list[LyricLine] = []
    writers: list[str] = []
    for raw_line in text.split('\n'):
        line = raw_line.strip()
        if not line:
            continue
        m_line = _LINE.match(line)
        if m_line:
            stamps = [_ms(*t.groups()) for t in _TIME.finditer(m_line.group(1))]
            content = m_line.group(2)
            words: list[Word] = []
            wt = list(_WORD_TIME.finditer(content))
            if wt:
                for i, m in enumerate(wt):
                    seg = content[m.end(): wt[i + 1].start() if i + 1 < len(wt) else len(content)]
                    if seg.strip():
                        words.append(Word(seg, _ms(*m.groups())))
                content = _WORD_TIME.sub('', content)
            content = ' '.join(content.split())
            low = content.lower()
            hit = next((p for p in _SONGWRITER_PREFIXES
                        if low.startswith(p) and len(low) > len(p) and low[len(p)] in ': '), None)
            # "Letra:"/"Composição:" exigem dois-pontos para não engolir versos que começam com essas palavras
            if hit and (low[len(hit)] == ':' or hit in ('written by', 'lyrics by', 'composed by')):
                writers.extend(_split_writers(content[len(hit):].lstrip(' :')))
                continue
            for st in stamps:
                synced.append(LyricLine(st, content, list(words) if len(stamps) == 1 else
                                        [Word(w.text, w.start_ms + (st - stamps[0])) for w in words]))
            continue
        m_meta = _META.match(line)
        if m_meta:
            key, val = m_meta.group(1).lower(), m_meta.group(2).strip()
            out.meta[key] = val
            if key == 'offset':
                try:
                    out.offset_ms = int(val)
                except ValueError:
                    pass
            elif key in _SONGWRITER_KEYS:
                writers.extend(_split_writers(val))
            continue
        plain.append(LyricLine(-1, ' '.join(_WORD_TIME.sub('', line).split())))

    out.songwriters = list(dict.fromkeys(writers))
    if synced:
        synced.sort(key=lambda ln: ln.time_ms)
        # Linhas vazias com timestamp marcam pausas; mantemos só como instrumental quando a pausa é longa
        lines: list[LyricLine] = []
        for i, ln in enumerate(synced):
            nxt = synced[i + 1].time_ms if i + 1 < len(synced) else None
            if not ln.text:
                if nxt is not None and nxt - ln.time_ms >= INSTRUMENTAL_GAP_MS:
                    lines.append(LyricLine(ln.time_ms, INSTRUMENTAL_MARK, instrumental=True))
                continue
            lines.append(ln)
        # Introdução e final instrumentais longos (mesmas regras do LrcParser do YumaPlayer)
        vocal = [ln for ln in lines if not ln.instrumental]
        if vocal and vocal[0].time_ms - INSTRUMENTAL_INTRO_MS >= INSTRUMENTAL_GAP_MS:
            lines.insert(0, LyricLine(INSTRUMENTAL_INTRO_MS, INSTRUMENTAL_MARK, instrumental=True))
        if vocal and duration_ms:
            outro_start = vocal[-1].time_ms + INSTRUMENTAL_OUTRO_TAIL_MS
            if duration_ms - outro_start >= INSTRUMENTAL_GAP_MS:
                lines.append(LyricLine(outro_start, INSTRUMENTAL_MARK, instrumental=True))
        filled = lines
        out.lines = filled
        out.synced = True
        out.word_synced = any(ln.words for ln in filled)
    else:
        out.lines = plain
    return out


def active_index(times: list[int], position_ms: int, user_offset_ms: int = 0, file_offset_ms: int = 0,
                 lead_ms: int = LINE_LEAD_MS) -> int:
    """Índice da linha ativa (busca binária). -1 antes da primeira linha.

    user_offset_ms positivo adianta a letra (aparece mais cedo), como no YumaPlayer (syncOffsetMs).
    """
    if not times or times[0] < 0:
        return -1
    effective = position_ms + user_offset_ms + file_offset_ms + lead_ms
    return bisect.bisect_right(times, effective) - 1


class LyricsClock:
    """Relógio suave entre as atualizações do player (YumaLyricsClock).

    O QMediaPlayer informa a posição em saltos; o relógio projeta a posição com o tempo real
    decorrido e corrige a deriva aos poucos, ou pula quando a diferença passa de DRIFT_SNAP_MS
    (seek, troca de faixa, travada do áudio).
    """

    def __init__(self, now=time.monotonic):
        self._now = now
        self._anchor_raw = 0
        self._anchor_t = now()
        self._last = 0
        self.playing = False
        self.speed = 1.0

    def reset(self, raw_ms: int = 0):
        self._anchor_raw = max(0, int(raw_ms))
        self._anchor_t = self._now()
        self._last = self._anchor_raw

    def set_playing(self, playing: bool, raw_ms: int | None = None):
        if raw_ms is not None:
            self.reset(raw_ms)
        else:
            self.reset(self.position())
        self.playing = bool(playing)

    def update(self, raw_ms: int) -> int:
        raw_ms = max(0, int(raw_ms))
        if not self.playing:
            self.reset(raw_ms)
            return raw_ms
        projected = self._projected()
        drift = raw_ms - projected
        if abs(drift) > DRIFT_SNAP_MS or raw_ms < self._last - DRIFT_SNAP_MS:
            self.reset(raw_ms)
            return raw_ms
        corrected = projected + int(drift * DRIFT_FACTOR)
        corrected = max(corrected, self._last)  # nunca anda para trás sem seek
        self._anchor_raw = corrected
        self._anchor_t = self._now()
        self._last = corrected
        return corrected

    def _projected(self) -> int:
        return self._anchor_raw + round((self._now() - self._anchor_t) * 1000 * self.speed)

    def position(self) -> int:
        if not self.playing:
            return self._anchor_raw
        pos = max(self._projected(), self._last)
        self._last = pos
        return pos


def track_cache_key(title: str, artist: str, duration_s: int = 0, track_id: str = '') -> str:
    if track_id:
        base = f'id:{track_id}'
    else:
        norm = lambda s: ' '.join(re.sub(r'[^\w]+', ' ', str(s or '').casefold()).split())
        base = f'{norm(artist)}|{norm(title)}|{int(duration_s or 0) // 2}'
    return hashlib.sha1(base.encode('utf-8')).hexdigest()[:20]


class LyricsCache:
    """Cache local de letras e do ajuste de sincronização por música (JSON por faixa)."""

    def __init__(self, root: Path, max_entries: int = 4000):
        self.root = Path(root)
        self.max_entries = max_entries
        self._lock = threading.Lock()

    def _path(self, key: str) -> Path:
        return self.root / key[:2] / f'{key}.json'

    def _read(self, key: str) -> dict:
        p = self._path(key)
        try:
            data = json.loads(p.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, key: str, data: dict) -> None:
        p = self._path(key)
        with self._lock:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(f'{p.name}.{threading.get_ident()}.tmp')
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
            tmp.replace(p)

    def get(self, key: str) -> str:
        return str(self._read(key).get('lyrics') or '')

    def put(self, key: str, lyrics: str, source: str = '') -> None:
        if not lyrics or not lyrics.strip():
            return
        data = self._read(key)
        data.update({'lyrics': lyrics, 'source': source, 'saved_at': int(time.time())})
        self._write(key, data)
        self._prune()

    def get_offset(self, key: str) -> int:
        try:
            return int(self._read(key).get('offset_ms') or 0)
        except (TypeError, ValueError):
            return 0

    def set_offset(self, key: str, offset_ms: int) -> None:
        data = self._read(key)
        data['offset_ms'] = int(offset_ms)
        self._write(key, data)

    def get_field(self, key: str, field: str, default=None):
        return self._read(key).get(field, default)

    def set_field(self, key: str, field: str, value) -> None:
        data = self._read(key)
        data[field] = value
        self._write(key, data)

    def _prune(self) -> None:
        try:
            files = sorted(self.root.glob('*/*.json'), key=lambda p: p.stat().st_mtime)
        except OSError:
            return
        for p in files[:max(0, len(files) - self.max_entries)]:
            try:
                p.unlink()
            except OSError:
                pass


def format_offset(offset_ms: int) -> str:
    if not offset_ms:
        return 'Sincronia original'
    sign = '+' if offset_ms > 0 else '−'
    return f'{sign}{abs(offset_ms) / 1000:.1f} s'
