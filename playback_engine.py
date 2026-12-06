"""Lógica de reprodução do Zero Music, sem Qt (testável).

Inspirado no motor do YumaPlayer (Smart Automix / dual-deck, normalização EBU R128, EQ de 5 bandas,
tempo e tom, timer para dormir, recuperação de travamentos), adaptado ao QMediaPlayer do desktop:
dois "decks" (QMediaPlayer + QAudioOutput) tocam juntos durante a transição, com curvas de
potência constante, e trocam de papel no fim.
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

# ---------------------------------------------------------------------------
# Crossfade / Automix
# ---------------------------------------------------------------------------
MIN_TRACK_FOR_FADE_MS = 30_000   # faixas curtas tocam inteiras, sem mixagem
END_GUARD_MS = 400               # margem para o backend entregar o último buffer


def crossfade_gains(t: float) -> tuple[float, float]:
    """Curva de potência constante (sem "buraco" de volume no meio). t em 0..1 -> (sai, entra)."""
    t = min(1.0, max(0.0, float(t)))
    return math.cos(t * math.pi / 2), math.sin(t * math.pi / 2)


def crossfade_start_ms(duration_ms: int, fade_ms: int) -> int:
    """Momento (ms) em que a próxima faixa entra. -1 = não mixar (faixa curta, fade desligado)."""
    if fade_ms <= 0 or duration_ms < MIN_TRACK_FOR_FADE_MS:
        return -1
    fade_ms = min(fade_ms, duration_ms // 3)
    return max(0, duration_ms - fade_ms - END_GUARD_MS)


def effective_fade_ms(duration_ms: int, fade_ms: int) -> int:
    return 0 if crossfade_start_ms(duration_ms, fade_ms) < 0 else min(fade_ms, duration_ms // 3)


# ---------------------------------------------------------------------------
# Normalização de volume (EBU R128 via filtro loudnorm do FFmpeg)
# ---------------------------------------------------------------------------
TARGET_LUFS = -14.0  # referência das plataformas de streaming


def parse_loudnorm(stderr_text: str) -> dict:
    """Extrai o JSON que `-af loudnorm=print_format=json` escreve no stderr."""
    m = re.search(r'\{[^{}]*"input_i"[^{}]*\}', stderr_text or '', re.S)
    if not m:
        return {}
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return {}
    out = {}
    for k in ('input_i', 'input_tp', 'input_lra'):
        try:
            v = float(data.get(k))
            if math.isfinite(v):
                out[k] = v
        except (TypeError, ValueError):
            pass
    return out


def normalization_gain(input_i: float | None, input_tp: float | None = None, target: float = TARGET_LUFS) -> float:
    """Ganho linear para chegar ao alvo. Só atenua (QAudioOutput não passa de 1.0) e nunca abaixa demais."""
    if input_i is None or not math.isfinite(input_i) or input_i < -70:
        return 1.0
    gain_db = target - input_i
    if input_tp is not None and math.isfinite(input_tp):
        gain_db = min(gain_db, -1.0 - input_tp)  # evita clipping de pico
    gain_db = max(-15.0, min(0.0, gain_db))
    return round(10 ** (gain_db / 20), 4)


def loudnorm_cmd(ffmpeg_bin: str, src: Path, max_seconds: int = 0) -> list[str]:
    cmd = [ffmpeg_bin, '-hide_banner', '-nostats', '-v', 'info', '-threads', '2', '-i', str(src)]
    if max_seconds:
        cmd += ['-t', str(int(max_seconds))]
    cmd += ['-vn', '-af', 'loudnorm=print_format=json', '-f', 'null', '-']
    return cmd


class LoudnessCache:
    """Medições por arquivo (caminho + tamanho + data), salvas em JSON."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.data: dict[str, dict] = {}
        try:
            loaded = json.loads(self.path.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                self.data = loaded
        except (OSError, ValueError):
            self.data = {}

    @staticmethod
    def key(src: Path) -> str:
        try:
            st = Path(src).stat()
            return f'{src}|{st.st_size}|{int(st.st_mtime)}'
        except OSError:
            return str(src)

    def get(self, src: Path) -> dict | None:
        return self.data.get(self.key(src))

    def put(self, src: Path, measure: dict) -> None:
        with self._lock:
            self.data[self.key(src)] = measure
            if len(self.data) > 20000:
                for k in list(self.data)[:len(self.data) - 20000]:
                    self.data.pop(k, None)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f'{self.path.name}.{threading.get_ident()}.tmp')
            tmp.write_text(json.dumps(self.data), encoding='utf-8')
            tmp.replace(self.path)


# ---------------------------------------------------------------------------
# Equalizador de 5 bandas + tom (pitch)
# ---------------------------------------------------------------------------
EQ_BANDS_HZ = (60, 230, 910, 3600, 14000)   # mesmas bandas do equalizador do Android/Yuma
EQ_LIMIT_DB = 12.0


def clamp_gains(gains) -> list[float]:
    vals = [float(g) for g in list(gains or [])[:len(EQ_BANDS_HZ)]]
    vals += [0.0] * (len(EQ_BANDS_HZ) - len(vals))
    return [round(max(-EQ_LIMIT_DB, min(EQ_LIMIT_DB, v)), 1) for v in vals]


def eq_filter(gains) -> str:
    """Cadeia de filtros FFmpeg para as 5 bandas; '' quando tudo está em 0 dB (bit-perfect)."""
    g = clamp_gains(gains)
    parts = [f'equalizer=f={f}:t=q:w=1.0:g={v:g}' for f, v in zip(EQ_BANDS_HZ, g) if abs(v) >= 0.1]
    if any(v > 0 for v in g):
        # reserva de volume para os reforços não estourarem
        parts.insert(0, f'volume={-max(g):g}dB')
    return ','.join(parts)


def pitch_filter(semitones: float, sample_rate: int = 44100) -> str:
    """Muda o tom sem mudar a velocidade (asetrate + atempo + aresample)."""
    st = max(-6.0, min(6.0, float(semitones or 0)))
    if abs(st) < 0.05:
        return ''
    ratio = 2 ** (st / 12)
    tempo = 1 / ratio
    chain = [f'asetrate={int(round(sample_rate * ratio))}', f'aresample={sample_rate}']
    while tempo < 0.5:
        chain.append('atempo=0.5')
        tempo /= 0.5
    while tempo > 2.0:
        chain.append('atempo=2.0')
        tempo /= 2.0
    chain.append(f'atempo={tempo:.6f}')
    return ','.join(chain)


def combine_filters(*parts: str) -> str:
    return ','.join(p for p in parts if p)


SPEED_STEPS = (0.75, 0.85, 0.9, 1.0, 1.1, 1.15, 1.25, 1.5)


# ---------------------------------------------------------------------------
# Timer para dormir
# ---------------------------------------------------------------------------
@dataclass
class SleepTimer:
    """Pausa depois de N minutos (com fade de 10 s) ou no fim da faixa atual."""
    deadline: float = 0.0
    end_of_track: bool = False
    FADE_S: float = 10.0

    def set_minutes(self, minutes: int, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self.end_of_track = False
        self.deadline = now + max(0, int(minutes)) * 60 if minutes else 0.0

    def set_end_of_track(self) -> None:
        self.deadline = 0.0
        self.end_of_track = True

    def cancel(self) -> None:
        self.deadline = 0.0
        self.end_of_track = False

    @property
    def active(self) -> bool:
        return bool(self.deadline) or self.end_of_track

    def remaining_s(self, now: float | None = None) -> float:
        if not self.deadline:
            return 0.0
        now = time.monotonic() if now is None else now
        return max(0.0, self.deadline - now)

    def volume_factor(self, now: float | None = None) -> float:
        """1.0 normalmente; cai até 0 nos últimos 10 s."""
        if not self.deadline:
            return 1.0
        rem = self.remaining_s(now)
        return 1.0 if rem >= self.FADE_S else rem / self.FADE_S

    def expired(self, now: float | None = None) -> bool:
        return bool(self.deadline) and self.remaining_s(now) <= 0.0

    def label(self, now: float | None = None) -> str:
        if self.end_of_track:
            return 'Fim da faixa'
        if not self.deadline:
            return ''
        rem = int(self.remaining_s(now))
        return f'{rem // 60}:{rem % 60:02d}'


# ---------------------------------------------------------------------------
# Recuperação de travamentos (stall) em streaming
# ---------------------------------------------------------------------------
class StallGuard:
    """Decide quando reabrir um stream travado e quando desistir (pula para a próxima)."""

    def __init__(self, stall_ms: int = 8000, max_retries: int = 2):
        self.stall_ms = stall_ms
        self.max_retries = max_retries
        self.reset()

    def reset(self) -> None:
        self._stalled_since = 0.0
        self.retries = 0

    def on_stalled(self, now: float | None = None) -> None:
        if not self._stalled_since:
            self._stalled_since = time.monotonic() if now is None else now

    def on_playing(self) -> None:
        self._stalled_since = 0.0

    def action(self, now: float | None = None) -> str:
        """'' (esperar), 'reopen' (pegar URL nova e voltar à mesma posição) ou 'skip'."""
        if not self._stalled_since:
            return ''
        now = time.monotonic() if now is None else now
        if (now - self._stalled_since) * 1000 < self.stall_ms:
            return ''
        self._stalled_since = now
        if self.retries < self.max_retries:
            self.retries += 1
            return 'reopen'
        return 'skip'


def next_index(current: int, count: int, shuffle: bool = False, rng=None) -> int:
    """Próxima posição na lista (usada também para pré-carregar a faixa seguinte)."""
    if count <= 0:
        return -1
    if shuffle:
        import random
        r = rng or random
        if count == 1:
            return 0
        n = r.randrange(count - 1)
        return n if n < current else n + 1
    return (current + 1) % count
