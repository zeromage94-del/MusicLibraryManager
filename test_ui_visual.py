"""Teste visual da interface Black & Gold em 4 resoluções (roda no CI do Windows).

Constrói a janela real fora da tela, passa pelas telas principais, verifica que nada exige uma
janela maior que a resolução testada e, se ZM_SCREENSHOT_DIR estiver definido, salva capturas.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
if os.name == 'nt' and Path(r'C:\Windows\Fonts').is_dir():
    os.environ.setdefault('QT_QPA_FONTDIR', r'C:\Windows\Fonts')  # offscreen não acha as fontes do sistema sozinho

try:
    import PySide6  # noqa: F401
    HAVE_QT = True
except Exception:  # pragma: no cover
    HAVE_QT = False

RESOLUTIONS = [(1280, 720), (1366, 768), (1920, 1080), (2560, 1440)]
LRC = ('[00:01.00]Primeira linha da letra\n[00:04.00]Segunda linha em destaque dourado\n'
       '[00:07.00]Terceira linha que vem a seguir\n[00:10.00]Quarta linha\n[00:13.00]Quinta linha\n')


def _demo_cover():
    from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPixmap
    pix = QPixmap(400, 400)
    p = QPainter(pix)
    g = QLinearGradient(0, 0, 400, 400)
    g.setColorAt(0, QColor('#7a1f5c'))
    g.setColorAt(0.5, QColor('#d4af37'))
    g.setColorAt(1, QColor('#123a6b'))
    p.fillRect(0, 0, 400, 400, g)
    p.end()
    return pix


def _fill_home(win):
    if getattr(win, '_demo_home', False):
        return
    win._demo_home = True
    for i, (t, a) in enumerate((('Kids', 'MGMT'), ('Last Nite', 'The Strokes'), ('Midnight City', 'M83'))):
        win.play_history.record({'title': t, 'artist': a}, now=1000 + i * 100)
    tracks = [{'title': f'Faixa {i}', 'artist': 'Artista', 'duration_s': 200} for i in range(12)]
    win._home_data = {'ts': 9e12, 'me': {'display_name': 'Felipe Silva'},
                      'mixes': [{'name': f'Mix diário {i}', 'subtitle': 'Rock • MGMT, The Strokes', 'tracks': tracks, 'image': ''}
                                for i in range(1, 6)],
                      'artists': [{'name': n, 'image': '', 'tracks': tracks} for n in ('MGMT', 'M83', 'Phoenix', 'Foals')],
                      'playlists': [{'id': 'p', 'name': 'Indie 2000s', 'count': 120, 'image': ''}]}
    win.refresh_home(force=False)


def _report_min_widths(win, mlm_app):
    """Imprime no log do CI quem força a largura mínima da janela (diagnóstico de responsividade)."""
    from PySide6.QtWidgets import QWidget

    def walk(w, depth=0, limit=3):
        if depth > limit:
            return
        kids = [c for c in w.findChildren(QWidget, options=__import__('PySide6.QtCore', fromlist=['Qt']).Qt.FindDirectChildrenOnly)]
        kids = sorted(kids, key=lambda c: -c.minimumSizeHint().width())[:4]
        for c in kids:
            mh = c.minimumSizeHint()
            txt = getattr(c, 'text', lambda: '')() if hasattr(c, 'text') else ''
            label = str(txt)[:40].encode('ascii', 'replace').decode('ascii')
            print(f'{"  " * depth}MINW {mh.width():5d}x{mh.height():4d} {type(c).__name__}#{c.objectName()} {label!r}')
            if mh.width() > 900 or mh.height() > 400:
                walk(c, depth + 1, limit)

    print(f'MINW window={win.minimumSizeHint().width()}x{win.minimumSizeHint().height()}')
    for i in range(win.stack.count()):
        print(f'MINW page {i}: {win.stack.widget(i).minimumSizeHint().width()}')
    walk(win.centralWidget(), 0, 6)


@unittest.skipUnless(HAVE_QT, 'PySide6 indisponível')
class UiVisualTests(unittest.TestCase):
    def test_main_screens_fit_all_resolutions(self):
        from PySide6.QtWidgets import QApplication
        import app as mlm_app

        qa = QApplication.instance() or QApplication([])
        qa.setStyle('Fusion')
        qa.setStyleSheet(mlm_app.QSS)
        out_dir = os.environ.get('ZM_SCREENSHOT_DIR', '')
        if out_dir:
            Path(out_dir).mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(mlm_app, 'app_data', lambda: Path(tmp) / 'appdata'), \
                patch.object(mlm_app.MainWindow, '_refresh_deps', lambda self, *a, **k: None), \
                patch.object(mlm_app.MainWindow, 'refresh_history', lambda self: None):
            win = mlm_app.MainWindow()
            try:
                win.show()
                qa.processEvents()
                hint = win.minimumSizeHint()
                _report_min_widths(win, mlm_app)
                screens = [
                    ('inicio', lambda: (_fill_home(win), win._switch(mlm_app.TAB_HOME))),
                    ('explorar', lambda: win._switch(mlm_app.TAB_EXPLORE)),
                    ('radio', lambda: (_fill_home(win), win._switch(mlm_app.TAB_RADIO))),
                    ('compacta', lambda: (win._set_sidebar_compact(True), win._switch(mlm_app.TAB_HOME))),
                    ('expandida', lambda: win._set_sidebar_compact(False)),
                    ('musicas', lambda: win._open_library_view('songs')),
                    ('artistas', lambda: win._open_library_view('artists')),
                    ('downloads', lambda: win._switch(mlm_app.TAB_DOWNLOADS)),
                    ('configuracoes', lambda: win._switch(mlm_app.TAB_SETTINGS)),
                    ('letras', lambda: (win._switch(mlm_app.TAB_NOW_PLAYING),
                                        win.np_drawer.isHidden() and win._open_np_drawer('lyrics'),
                                        win._load_np_content('lyrics'),
                                        win._apply_pixmap_visuals(_demo_cover(), 'Faixa de Teste', 'Artista', 'FLAC 24-bit / 96 kHz'),
                                        win.np_lyrics_view.set_lyrics(LRC), win.np_lyrics_view.update_position(4200),
                                        win.np_sync_bar.setVisible(True),
                                        win.np_lyrics_view.set_extras(romaji=['', 'saranghae', '', '', ''],
                                                                      transl=['', 'Te amo (tradução)', '', '', '']),
                                        win.np_lyrics_view.set_show(romaji=True, transl=True))),
                ]
                for w, h in RESOLUTIONS:
                    win.resize(w, h)
                    for name, go in screens:
                        go()
                        for _ in range(6):
                            qa.processEvents()
                        if out_dir and ((w, h) in ((1280, 720), (1920, 1080)) or name == 'inicio'):
                            win.grab().save(str(Path(out_dir) / f'{w}x{h}_{name}.png'))
                    win._switch(mlm_app.TAB_EXPLORE)
                for w, h in RESOLUTIONS:
                    self.assertLessEqual(hint.width(), w, f'janela exige {hint.width()}px de largura (> {w})')
                    self.assertLessEqual(hint.height(), h, f'janela exige {hint.height()}px de altura (> {h})')
                lv = win.np_lyrics_view
                self.assertIn('#D4AF37', lv._labels[lv._active_idx].styleSheet())
            finally:
                win.close()


if __name__ == '__main__':
    unittest.main()
