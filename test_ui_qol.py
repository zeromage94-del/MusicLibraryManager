"""Quality-of-life features: link detection, clipboard offer, drag & drop, Ctrl+K, diagnostics."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import ui_qol

try:
    import PySide6  # noqa: F401
    _HAS_QT = True
except Exception:
    _HAS_QT = False


class LinkDetectionTest(unittest.TestCase):
    def test_extracts_supported_links_and_dedupes(self):
        text = ('olha https://open.spotify.com/playlist/37i9dQZF1DX0XUsuxWHRQd?si=1, '
                'e https://tidal.com/browse/album/123456. de novo '
                'https://open.spotify.com/playlist/37i9dQZF1DX0XUsuxWHRQd?si=1 '
                'https://youtu.be/dQw4w9WgXcQ spotify:track:4uLU6hMCjMI75M1A2tKUQC '
                'https://exemplo.com/nada')
        links = ui_qol.extract_music_links(text)
        self.assertEqual(links, [
            'https://open.spotify.com/playlist/37i9dQZF1DX0XUsuxWHRQd?si=1',
            'https://tidal.com/browse/album/123456',
            'https://youtu.be/dQw4w9WgXcQ',
            'spotify:track:4uLU6hMCjMI75M1A2tKUQC',
        ])

    def test_no_links(self):
        self.assertEqual(ui_qol.extract_music_links('só texto https://google.com'), [])
        self.assertEqual(ui_qol.extract_music_links(None), [])

    def test_describe(self):
        self.assertEqual(ui_qol.describe_links(['https://open.spotify.com/track/x']), 'link do Spotify')
        self.assertEqual(ui_qol.describe_links(['a', 'b']), '2 links de música')

    def test_clipboard_offer_only_once_and_not_if_queued(self):
        offer = ui_qol.ClipboardOffer()
        url = 'https://tidal.com/browse/track/1'
        self.assertEqual(offer.check(url), [url])
        self.assertEqual(offer.check(url), [])  # same clipboard: not offered twice
        offer2 = ui_qol.ClipboardOffer()
        self.assertEqual(offer2.check(url, already_in_box=url + '\n'), [])

    def test_memory_reading(self):
        mem = ui_qol.process_memory_mb()
        self.assertTrue(mem is None or mem > 1)


@unittest.skipUnless(_HAS_QT, 'PySide6 required')
class MainWindowQolTest(unittest.TestCase):
    def test_window_features(self):
        from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
        from PySide6.QtGui import QDropEvent
        from PySide6.QtWidgets import QApplication
        import app as mlm
        qa = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(mlm, 'app_data', lambda: Path(tmp) / 'appdata'), \
                patch.object(mlm.MainWindow, '_refresh_deps', lambda self, *a, **k: None), \
                patch.object(mlm.MainWindow, 'refresh_history', lambda self: None), \
                patch.object(mlm.MainWindow, 'add_jobs', lambda self: None):
            w = mlm.MainWindow()
            w.resize(1280, 800)
            w.show()
            qa.processEvents()

            # Ctrl+K focuses the omnibar
            w._focus_omnibar()
            qa.processEvents()
            self.assertTrue(w.omni_input.hasFocus() or qa.focusWidget() is w.omni_input)

            # Copied link -> banner offer -> accepted -> link lands in the download box
            qa.clipboard().setText('https://open.spotify.com/album/abc123XYZ')
            w._on_app_state_changed(Qt.ApplicationActive)
            self.assertTrue(w._link_banner.isVisible())
            w._link_banner._accept()
            self.assertIn('https://open.spotify.com/album/abc123XYZ', w.links.toPlainText())
            # Same clipboard is not offered again
            w._link_banner.hide()
            w._on_app_state_changed(Qt.ApplicationActive)
            self.assertFalse(w._link_banner.isVisible())

            # Drag & drop of a link anywhere on the window
            md = QMimeData()
            md.setUrls([QUrl('https://tidal.com/browse/playlist/xyz-1')])
            ev = QDropEvent(QPointF(200, 200), Qt.CopyAction, md, Qt.LeftButton, Qt.NoModifier)
            w.dropEvent(ev)
            self.assertIn('https://tidal.com/browse/playlist/xyz-1', w.links.toPlainText())

            # Diagnostics overlay toggles and shows real readings
            w._toggle_diagnostics()
            self.assertTrue(w._diag.isVisible())
            self.assertIn('Hz', w._diag.text())
            w._toggle_diagnostics()
            self.assertFalse(w._diag.isVisible())
            w.close()
            w.deleteLater()
            qa.processEvents()


class EtaTests(unittest.TestCase):
    def test_no_estimate_without_enough_data(self):
        self.assertIsNone(ui_qol.estimate_remaining_s(5, 50))
        self.assertIsNone(ui_qol.estimate_remaining_s(60, 1))
        self.assertIsNone(ui_qol.estimate_remaining_s(60, 100))
        self.assertIsNone(ui_qol.estimate_remaining_s(60, None))

    def test_linear_estimate_and_format(self):
        self.assertAlmostEqual(ui_qol.estimate_remaining_s(60, 25), 180)
        self.assertEqual(ui_qol.format_eta(180), '~3 min restantes')
        self.assertEqual(ui_qol.format_eta(42), '~45 s restantes')
        self.assertEqual(ui_qol.format_eta(3900), '~1 h 05 min restantes')
        self.assertEqual(ui_qol.format_eta(None), '')



if __name__ == '__main__':
    unittest.main()
