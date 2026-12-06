"""Painel de metadados da Biblioteca: janela real (offscreen) + arquivos reais.

Seleciona A e depois B e garante que todos os campos mudam e nada da faixa A sobra.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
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

FFMPEG = shutil.which('ffmpeg')


@unittest.skipUnless(HAVE_QT and FFMPEG, 'PySide6/ffmpeg indisponível')
class MetadataPanelTests(unittest.TestCase):
    def _wait(self, qa, cond, timeout=8.0):
        end = time.time() + timeout
        while time.time() < end:
            qa.processEvents()
            if cond():
                return True
            time.sleep(0.02)
        return False

    def test_selection_updates_all_fields_without_leftovers(self):
        from PySide6.QtWidgets import QApplication
        import app as mlm_app
        import track_metadata as tm
        from test_track_metadata import JPEG, FORMATS, make_audio

        qa = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(mlm_app, 'app_data', lambda: Path(tmp) / 'appdata'), \
                patch.object(mlm_app.MainWindow, '_refresh_deps', lambda self, *a, **k: None), \
                patch.object(mlm_app.MainWindow, 'refresh_history', lambda self: None):
            lib = Path(tmp) / 'lib'
            lib.mkdir()
            a = lib / 'a.flac'
            b = lib / 'b.mp3'
            make_audio(a, FORMATS['.flac'])
            make_audio(b, FORMATS['.mp3'])
            tm.write_track_metadata(a, {'title': 'Alpha (feat. Guest)', 'artist': 'Artist A', 'album': 'Album A',
                                        'date': '2019', 'isrc': 'USAAA1900001', 'genre': 'Jazz', 'track_number': '2'}, JPEG)
            tm.write_track_metadata(b, {'title': 'Beta', 'artist': 'Artist B'})
            win = mlm_app.MainWindow()
            try:
                win.show()
                win._load_track_details(a)
                self.assertTrue(self._wait(qa, lambda: win.det_title.text() == 'Alpha (feat. Guest)'))
                self.assertEqual(win.det_artist.text(), 'Artist A')
                self.assertEqual(win.det_vals['album'].text(), 'Album A')
                self.assertEqual(win.det_vals['year'].text(), '2019')
                self.assertEqual(win.det_vals['isrc'].text(), 'USAAA1900001')
                self.assertEqual(win.det_vals['genre'].text(), 'Jazz')
                self.assertEqual(win.det_vals['featured'].text(), 'Guest')
                self.assertEqual(win.det_vals['codec'].text(), 'FLAC')
                self.assertEqual(win.det_vals['sample_rate'].text(), '96 kHz')
                self.assertEqual(win.det_vals['bit_depth'].text(), '24 bits')
                self.assertFalse(win.det_cover.pixmap().isNull())
                self.assertEqual(win.det_badge.text(), 'HI-RES LOSSLESS')

                win._load_track_details(b)
                self.assertTrue(self._wait(qa, lambda: win.det_title.text() == 'Beta'))
                self.assertEqual(win.det_artist.text(), 'Artist B')
                for k in ('album', 'year', 'isrc', 'genre', 'featured', 'bit_depth'):
                    self.assertEqual(win.det_vals[k].text(), '—', k)
                self.assertTrue(win.det_cover.pixmap().isNull())
                self.assertEqual(win.det_vals['codec'].text(), 'MP3')
                self.assertEqual(win.det_badge.text(), 'COM PERDAS')
                self.assertIn('álbum', win.det_status.text())
                self.assertTrue(win.det_fix_btn.isEnabled())

                # resposta atrasada de uma seleção anterior não pode sobrescrever a atual
                stale = tm.read_track_metadata(a)
                win._on_track_details_ready(win._details_req - 1, stale, None)
                self.assertEqual(win.det_title.text(), 'Beta')

                # seleção via tabela da biblioteca (fluxo real) também atualiza o painel
                win.lib_table.setRowCount(1)
                it = mlm_app.QTableWidgetItem('Alpha')
                it.setData(mlm_app.Qt.UserRole, str(a))
                win.lib_table.setItem(0, 0, it)
                win._current_play_track = {'title': 'Outra', 'path': str(b)}
                win._last_cover_path = str(b)
                win.lib_table.selectRow(0)
                win._on_library_selection_changed()
                self.assertTrue(self._wait(qa, lambda: win.det_vals['album'].text() == 'Album A'))
                # a música tocando continua sendo a capa do player
                self.assertEqual(win._last_cover_path, str(b))
            finally:
                win.close()


if __name__ == '__main__':
    unittest.main()
