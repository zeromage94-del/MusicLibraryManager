"""Mini player, fila que volta depois de fechar e backup de configurações (sem segredos)."""
import json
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


@unittest.skipUnless(HAVE_QT, 'PySide6 ausente')
class PcExtrasTest(unittest.TestCase):
    def test_extras(self):
        from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox
        import app as mlm_app

        qa = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            appdata = Path(tmp) / 'appdata'
            appdata.mkdir()
            with patch.object(mlm_app, 'app_data', lambda: appdata), \
                    patch.object(mlm_app.MainWindow, '_refresh_deps', lambda self, *a, **k: None), \
                    patch.object(mlm_app.MainWindow, 'refresh_history', lambda self: None), \
                    patch.object(QMessageBox, 'information', lambda *a, **k: None), \
                    patch.object(QMessageBox, 'warning', lambda *a, **k: None):
                win = mlm_app.MainWindow()
                try:
                    # fila pendente: salva e volta para a caixa de links
                    win.queue.append(('TIDAL', 'https://tidal.com/track/1', 0, Path(tmp), False, 'Max', 'organized', 0, 'Faixa 1'))
                    win._save_pending_downloads()
                    self.assertTrue((appdata / 'pending_downloads.json').is_file())
                    win.queue.clear()
                    win._restore_pending_downloads()
                    self.assertIn('https://tidal.com/track/1', win.links.toPlainText())
                    self.assertFalse((appdata / 'pending_downloads.json').exists())

                    # backup sem segredos
                    win.settings.setValue('zzTestTheme', 'gold')
                    win.settings.setValue('zzTestAccessToken', 'NAO-EXPORTAR')
                    out = Path(tmp) / 'cfg.json'
                    with patch.object(QFileDialog, 'getSaveFileName', lambda *a, **k: (str(out), '')):
                        win.export_settings()
                    data = json.loads(out.read_text(encoding='utf-8'))['settings']
                    self.assertEqual(data.get('zzTestTheme'), 'gold')
                    self.assertNotIn('zzTestAccessToken', data)
                    win.settings.setValue('zzTestTheme', 'outro')
                    with patch.object(QFileDialog, 'getOpenFileName', lambda *a, **k: (str(out), '')):
                        win.import_settings()
                    self.assertEqual(win.settings.value('zzTestTheme'), 'gold')

                    # mini player abre e mostra a faixa atual
                    win.bottom_title.setText('Kids')
                    win.toggle_mini_player()
                    qa.processEvents()
                    self.assertTrue(win._mini_player.isVisible())
                    self.assertIn('Kids', win._mini_player.title.text())
                    win._mini_player._restore()
                    self.assertFalse(win._mini_player.isVisible())
                finally:
                    win.settings.remove('zzTestTheme')
                    win.settings.remove('zzTestAccessToken')
                    win.queue.clear()
                    win.close()
                    qa.processEvents()


if __name__ == '__main__':
    unittest.main()
