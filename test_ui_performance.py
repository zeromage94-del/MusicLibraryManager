"""Performance / leak-hygiene tests for the desktop UI.

These do not measure FPS (impossible headless) — they assert the behaviours that
keep the UI light under a high refresh rate: continuous animations stop when they
are not visible, reduced motion suspends them, screen transitions do not leave
graphics effects or animations attached, and repeated navigation does not grow an
unbounded number of animation objects.
"""

import gc
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

try:
    import PySide6  # noqa: F401
    _HAS_QT = True
except Exception:
    _HAS_QT = False


@unittest.skipUnless(_HAS_QT, 'PySide6 required')
class ContinuousAnimationTest(unittest.TestCase):
    def setUp(self):
        from PySide6.QtWidgets import QApplication
        self.qa = QApplication.instance() or QApplication([])
        import ui_motion
        ui_motion.set_reduced_motion(False)
        ui_motion.set_refresh_hz(144)

    def test_waveform_pulse_stops_when_not_playing(self):
        import app as mlm
        w = mlm.PowerampWaveformBar('seed')
        w.show()
        self.qa.processEvents()
        w.set_playing(True)
        self.qa.processEvents()
        # Paced to the detected refresh rate, not a hard-coded 45 ms.
        import ui_motion
        self.assertEqual(w._pulse_timer.interval(), ui_motion.frame_interval_ms())
        w.set_playing(False)
        self.assertFalse(w._pulse_timer.isActive())
        w.hide()
        w.deleteLater()

    def test_reduced_motion_suspends_waveform(self):
        import app as mlm
        import ui_motion
        w = mlm.PowerampWaveformBar('seed')
        w.show()
        w.set_playing(True)
        ui_motion.set_reduced_motion(True)
        w._tick_pulse()  # next tick should notice reduced motion and stop
        self.assertFalse(w._pulse_timer.isActive())
        ui_motion.set_reduced_motion(False)
        w.deleteLater()

    def test_frame_interval_follows_refresh(self):
        import ui_motion
        ui_motion.set_refresh_hz(180)
        self.assertEqual(ui_motion.frame_interval_ms(), 6)
        ui_motion.set_refresh_hz(60)
        self.assertEqual(ui_motion.frame_interval_ms(), 17)


@unittest.skipUnless(_HAS_QT, 'PySide6 required')
class NavigationLeakTest(unittest.TestCase):
    def test_repeated_tab_switch_does_not_accumulate_animations(self):
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QPropertyAnimation
        import app as mlm
        qa = QApplication.instance() or QApplication([])
        qa.setStyleSheet(mlm.QSS)
        import ui_motion
        ui_motion.set_reduced_motion(False)
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(mlm, 'app_data', lambda: Path(tmp) / 'appdata'), \
                patch.object(mlm.MainWindow, '_refresh_deps', lambda self, *a, **k: None), \
                patch.object(mlm.MainWindow, 'refresh_history', lambda self: None):
            win = mlm.MainWindow()
            win.show()
            qa.processEvents()
            tabs = [mlm.TAB_HOME, mlm.TAB_EXPLORE, mlm.TAB_DOWNLOADS, mlm.TAB_SETTINGS, mlm.TAB_RADIO]

            def count_anims():
                gc.collect()
                return sum(1 for o in gc.get_objects() if isinstance(o, QPropertyAnimation))

            # Warm up a few cycles so one-time animations are created, then measure.
            for _ in range(3):
                for t in tabs:
                    win._switch(t)
                    for _ in range(4):
                        qa.processEvents()
            baseline = count_anims()
            for _ in range(20):
                for t in tabs:
                    win._switch(t)
                    for _ in range(4):
                        qa.processEvents()
            after = count_anims()
            # Transient reveal animations must be cleaned up; allow a small margin
            # for in-flight ones, but not growth proportional to the 100 switches.
            self.assertLess(after - baseline, 25,
                            f'animações cresceram de {baseline} para {after} após 100 trocas de tela')
            # The active reveal animation reference must not pin an object forever.
            self.assertIsNone(getattr(win, '_active_reveal_anim', None))
            win.close()
            win.deleteLater()
            qa.processEvents()


if __name__ == '__main__':
    unittest.main()
