"""Quality-of-life helpers for the desktop UI.

- ``extract_music_links``: finds TIDAL / Spotify / YouTube (Music) / SoundCloud / Bandcamp links
  in any text (clipboard, drag & drop).
- ``ClipboardOffer``: decides whether a copied link is worth offering (only once per text, and
  not when it is already in the download box).
- ``LinkBanner``: slim, non-modal bar at the top of the window ("Link copiado — Baixar?").
- ``DiagnosticsOverlay``: optional on-screen readout of the detected refresh rate, how many times
  per second the window actually repaints, and process memory, so the user can measure on their
  own monitor (nothing here is estimated: every number is read from the running app).
"""

from __future__ import annotations

import os
import re
import sys
import time

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QWidget

import ui_motion

_LINK_RE = re.compile(
    r'(?:https?://(?:www\.|listen\.|open\.|music\.|m\.)?'
    r'(?:tidal\.com|spotify\.com|youtube\.com|youtu\.be|soundcloud\.com|[\w-]+\.bandcamp\.com)'
    r'/[^\s<>"\']+|spotify:(?:track|album|playlist|artist):[A-Za-z0-9]+)',
    re.IGNORECASE,
)


def extract_music_links(text: str | None) -> list[str]:
    """Return the music links found in ``text`` (deduplicated, original order)."""
    if not text:
        return []
    seen: list[str] = []
    for m in _LINK_RE.finditer(text):
        url = m.group(0).rstrip('.,;:!?)]}')
        if url not in seen:
            seen.append(url)
    return seen


def describe_links(links: list[str]) -> str:
    """Short human label for a set of links, e.g. 'link do Spotify' / '3 links'."""
    if not links:
        return ''
    if len(links) > 1:
        return f'{len(links)} links de música'
    low = links[0].lower()
    for key, name in (('tidal', 'TIDAL'), ('spotify', 'Spotify'), ('youtu', 'YouTube'),
                      ('soundcloud', 'SoundCloud'), ('bandcamp', 'Bandcamp')):
        if key in low:
            return f'link do {name}'
    return 'link de música'


class ClipboardOffer:
    """Offers each copied link set only once, and never one already queued."""

    def __init__(self):
        self._last_text = None

    def check(self, clipboard_text: str | None, already_in_box: str = '') -> list[str]:
        text = (clipboard_text or '').strip()
        if not text or text == self._last_text:
            return []
        links = [u for u in extract_music_links(text) if u not in (already_in_box or '')]
        if not links:
            return []
        self._last_text = text
        return links


class LinkBanner(QFrame):
    """Non-modal bar shown at the top of a window; hides itself after a timeout."""

    accepted = Signal(list)

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName('linkBanner')
        self.setStyleSheet(
            '#linkBanner{background:#1b1c1f;border:1px solid #D4AF37;border-radius:12px;}'
            '#linkBanner QLabel{color:#f1f1f1;font-weight:600;}'
            '#linkBanner QPushButton{padding:5px 12px;border-radius:9px;}'
        )
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 8, 8, 8)
        lay.setSpacing(8)
        self._lbl = QLabel('')
        self._ok = QPushButton('Adicionar à fila')
        self._ok.setObjectName('primary')
        self._no = QPushButton('Ignorar')
        lay.addWidget(self._lbl, 1)
        lay.addWidget(self._ok)
        lay.addWidget(self._no)
        self._links: list[str] = []
        self._ok.clicked.connect(self._accept)
        self._no.clicked.connect(self.hide)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)
        self.hide()

    def offer(self, links: list[str], message: str, button: str = 'Adicionar à fila', timeout_ms: int = 15000):
        self._links = list(links)
        self._lbl.setText(message)
        self._ok.setText(button)
        self._ok.setVisible(bool(links))
        self.adjustSize()
        self.reposition()
        self.show()
        self.raise_()
        self._timer.start(timeout_ms)

    def reposition(self):
        par = self.parentWidget()
        if par is None:
            return
        w = min(max(420, self.sizeHint().width()), max(300, par.width() - 40))
        self.resize(w, self.sizeHint().height())
        self.move((par.width() - w) // 2, 74)

    def _accept(self):
        links = self._links
        self.hide()
        if links:
            self.accepted.emit(links)


def process_memory_mb() -> float | None:
    """Resident memory of this process in MB, or None if it cannot be read."""
    try:
        if sys.platform.startswith('win'):
            import ctypes
            from ctypes import wintypes

            class PMC(ctypes.Structure):
                _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD),
                            ('PeakWorkingSetSize', ctypes.c_size_t), ('WorkingSetSize', ctypes.c_size_t),
                            ('QuotaPeakPagedPoolUsage', ctypes.c_size_t), ('QuotaPagedPoolUsage', ctypes.c_size_t),
                            ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t), ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
                            ('PagefileUsage', ctypes.c_size_t), ('PeakPagefileUsage', ctypes.c_size_t)]
            pmc = PMC()
            pmc.cb = ctypes.sizeof(PMC)
            h = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
                return pmc.WorkingSetSize / 1048576.0
            return None
        with open(f'/proc/{os.getpid()}/status', encoding='ascii') as fh:
            for line in fh:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1]) / 1024.0
    except Exception:
        return None
    return None


class _RepaintCounter(QObject):
    """Counts real repaint passes (UpdateRequest) of a top-level window."""

    def __init__(self, target: QWidget):
        super().__init__(target)
        self.count = 0
        target.installEventFilter(self)

    def eventFilter(self, obj, ev):  # noqa: N802 - Qt API
        if ev.type() == QEvent.UpdateRequest:
            self.count += 1
        return False


class DiagnosticsOverlay(QLabel):
    """Ctrl+Shift+D readout: monitor Hz, continuous-animation cadence, repaints/s, memory."""

    def __init__(self, window: QWidget):
        super().__init__(window)
        self._win = window
        self.setObjectName('diagOverlay')
        self.setStyleSheet(
            '#diagOverlay{background:rgba(10,10,12,215);color:#D4AF37;border:1px solid #3a3a3a;'
            'border-radius:8px;padding:6px 10px;font-family:Consolas,monospace;font-size:11px;}'
        )
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._counter = _RepaintCounter(window)
        self._last_count = 0
        self._last_t = time.perf_counter()
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self.hide()

    def toggle(self):
        if self.isVisible():
            self._timer.stop()
            self.hide()
            return
        self._last_count = self._counter.count
        self._last_t = time.perf_counter()
        self._tick()
        self.show()
        self.raise_()
        self._timer.start()

    def _tick(self):
        now = time.perf_counter()
        dt = max(1e-3, now - self._last_t)
        rps = (self._counter.count - self._last_count) / dt
        self._last_count = self._counter.count
        self._last_t = now
        mem = process_memory_mb()
        lines = [
            f'Tela: {ui_motion.refresh_hz():.0f} Hz',
            f'Animação contínua: {ui_motion.frame_interval_ms()} ms/quadro',
            f'Repinturas da janela: {rps:.0f}/s',
            'Memória: ' + (f'{mem:.0f} MB' if mem is not None else 'n/d'),
            'Animações reduzidas' if ui_motion.reduced_motion() else 'Animações normais',
        ]
        self.setText('\n'.join(lines))
        self.adjustSize()
        par = self._win
        self.move(par.width() - self.width() - 16, par.height() - self.height() - 110)


def estimate_remaining_s(elapsed_s: float, pct) -> float | None:
    """Linear estimate of the seconds left for a job from its own elapsed time and percent.

    Returns None while there is too little data to say anything honest (under 10 s or 3 %).
    """
    try:
        pct = float(pct)
    except (TypeError, ValueError):
        return None
    if elapsed_s < 10 or pct < 3 or pct >= 100:
        return None
    return elapsed_s * (100.0 - pct) / pct


def format_eta(seconds: float | None) -> str:
    """'~45 s restantes', '~3 min restantes', '~1 h 05 min restantes' (empty when unknown)."""
    if seconds is None or seconds < 0:
        return ''
    s = int(round(seconds))
    if s < 60:
        return f'~{max(5, (s + 4) // 5 * 5)} s restantes'
    m = (s + 30) // 60
    if m < 60:
        return f'~{m} min restantes'
    return f'~{m // 60} h {m % 60:02d} min restantes'


SHORTCUTS_HELP = [
    ('Ctrl+K', 'Ir para a busca / colar link'),
    ('Espaço', 'Tocar / pausar'),
    ('Teclas de mídia', 'Tocar, pausar, próxima, anterior'),
    ('Ctrl+M', 'Mini player'),
    ('F11', 'Tela cheia'),
    ('Esc', 'Fechar painel / sair da tela cheia'),
    ('Ctrl+Shift+D', 'Modo diagnóstico (Hz, repinturas/s, memória)'),
    ('F1', 'Esta lista de atalhos'),
    ('Arrastar e soltar', 'Solte links de música na janela para adicioná-los'),
]
