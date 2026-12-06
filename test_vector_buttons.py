"""ZButton: leading symbols/emoji in button labels become vector icons (no emoji left in the UI)."""

import os
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

try:
    import PySide6  # noqa: F401
    _HAS_QT = True
except Exception:
    _HAS_QT = False


@unittest.skipUnless(_HAS_QT, 'PySide6 required')
class ZButtonTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.qa = QApplication.instance() or QApplication([])

    def test_symbol_becomes_icon_and_text_is_clean(self):
        import app as mlm
        b = mlm.ZButton('⬇ Baixar Selecionadas')
        self.assertEqual(b.text(), 'Baixar Selecionadas')
        self.assertFalse(b.icon().isNull())

    def test_icon_only_button(self):
        import app as mlm
        b = mlm.ZButton('⏸')
        self.assertEqual(b.text(), '')
        self.assertFalse(b.icon().isNull())

    def test_dynamic_settext_switches_icon(self):
        import app as mlm
        b = mlm.ZButton('⏸ Pausar Fila')
        b.setText('▶ Retomar Fila')
        self.assertEqual(b.text(), 'Retomar Fila')
        self.assertFalse(b.icon().isNull())
        b.setText('Sem símbolo')
        self.assertEqual(b.text(), 'Sem símbolo')
        self.assertTrue(b.icon().isNull())

    def test_plain_label_untouched(self):
        import app as mlm
        b = mlm.ZButton('Salvar')
        self.assertEqual(b.text(), 'Salvar')
        self.assertTrue(b.icon().isNull())

    def test_every_mapped_symbol_draws_something(self):
        import app as mlm
        from PySide6.QtGui import QColor
        for sym, kind in mlm._SYMBOL_ICON.items():
            img = mlm._make_player_icon(kind, '#ffffff', 32).pixmap(32, 32).toImage()
            painted = any(QColor(img.pixel(x, y)).alpha() > 0 for x in range(32) for y in range(32))
            self.assertTrue(painted, f'ícone vazio para {sym!r} ({kind})')

    def test_no_raw_qt_label_widgets_constructed(self):
        """Every button/checkbox/radio/combo goes through the vector-aware subclasses."""
        import re
        with open(os.path.join(os.path.dirname(__file__), 'app.py'), encoding='utf-8') as fh:
            src = fh.read()
        start = src.index('class _VecLabelMixin:')
        end = src.index('\n\n\n', src.index('class ZComboBox(QComboBox):'))
        outside = src[:start] + src[end:]
        for qt in ('QPushButton', 'QCheckBox', 'QRadioButton', 'QComboBox'):
            self.assertIsNone(re.search(r'(?<![\w.#])' + qt + r'\(', outside), f'{qt} criado sem a subclasse Z')

    def test_checkbox_and_combo_vectorized(self):
        import app as mlm
        c = mlm.ZCheckBox('✨ Sugerir músicas')
        self.assertEqual(c.text(), 'Sugerir músicas')
        self.assertFalse(c.icon().isNull())
        cb = mlm.ZComboBox()
        cb.addItem('⌚ MP3 Relógio', 'mp3_watch')
        cb.addItem('Normal', 'n')
        self.assertEqual(cb.itemText(0), 'MP3 Relógio')
        self.assertEqual(cb.itemData(0), 'mp3_watch')
        self.assertFalse(cb.itemIcon(0).isNull())
        self.assertTrue(cb.itemIcon(1).isNull())


if __name__ == '__main__':
    unittest.main()
