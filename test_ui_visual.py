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

try:
    import PySide6  # noqa: F401
    HAVE_QT = True
except Exception:  # pragma: no cover
    HAVE_QT = False

RESOLUTIONS = [(1280, 720), (1366, 768), (1920, 1080), (2560, 1440)]
LRC = ('[00:01.00]Primeira linha da letra\n[00:04.00]Segunda linha em destaque dourado\n'
       '[00:07.00]Terceira linha que vem a seguir\n[00:10.00]Quarta linha\n[00:13.00]Quinta linha\n')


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
                screens = [
                    ('inicio', lambda: win._switch(mlm_app.TAB_EXPLORE)),
                    ('musicas', lambda: win._open_library_view('songs')),
                    ('artistas', lambda: win._open_library_view('artists')),
                    ('downloads', lambda: win._switch(mlm_app.TAB_DOWNLOADS)),
                    ('configuracoes', lambda: win._switch(mlm_app.TAB_SETTINGS)),
                    ('letras', lambda: (win._switch(mlm_app.TAB_NOW_PLAYING),
                                        win.np_drawer.isHidden() and win._open_np_drawer('lyrics'),
                                        win.np_lyrics_view.set_lyrics(LRC), win.np_lyrics_view.update_position(4200),
                                        win.np_sync_bar.setVisible(True))),
                ]
                for w, h in RESOLUTIONS:
                    self.assertLessEqual(hint.width(), w, f'janela exige {hint.width()}px de largura (> {w})')
                    self.assertLessEqual(hint.height(), h, f'janela exige {hint.height()}px de altura (> {h})')
                    win.resize(w, h)
                    for name, go in screens:
                        go()
                        for _ in range(6):
                            qa.processEvents()
                        self.assertEqual(win.width(), w)
                        if out_dir and ((w, h) in ((1280, 720), (1920, 1080)) or name == 'inicio'):
                            win.grab().save(str(Path(out_dir) / f'{w}x{h}_{name}.png'))
                    win._switch(mlm_app.TAB_EXPLORE)
                lv = win.np_lyrics_view
                self.assertIn('#D4AF37', lv._labels[lv._active_idx].styleSheet())
            finally:
                win.close()


if __name__ == '__main__':
    unittest.main()
