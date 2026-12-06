"""Tests for the central motion / refresh-rate policy (no GUI needed)."""

import unittest

import ui_motion as m


class RefreshClampTest(unittest.TestCase):
    def setUp(self):
        m.set_refresh_hz(60)
        m.set_reduced_motion(False)

    def test_clamp_band(self):
        self.assertEqual(m.set_refresh_hz(240), 180.0)
        self.assertEqual(m.set_refresh_hz(30), 60.0)
        self.assertEqual(m.set_refresh_hz(144), 144.0)

    def test_bad_values_fall_back(self):
        self.assertEqual(m.set_refresh_hz(0), 60.0)
        self.assertEqual(m.set_refresh_hz(-5), 60.0)
        self.assertEqual(m.set_refresh_hz(float('nan')), 60.0)
        self.assertEqual(m.set_refresh_hz('nonsense'), 60.0)

    def test_frame_interval(self):
        m.set_refresh_hz(60)
        self.assertEqual(m.frame_interval_ms(), 17)  # round(16.67)
        m.set_refresh_hz(120)
        self.assertEqual(m.frame_interval_ms(), 8)
        m.set_refresh_hz(144)
        self.assertEqual(m.frame_interval_ms(), 7)
        m.set_refresh_hz(180)
        self.assertEqual(m.frame_interval_ms(), 6)


class ReducedMotionTest(unittest.TestCase):
    def setUp(self):
        m.set_reduced_motion(False)

    def test_duration_scales(self):
        self.assertEqual(m.duration(200), 200)
        m.set_reduced_motion(True)
        self.assertEqual(m.duration(200), 0)
        self.assertEqual(m.duration(0), 0)

    def test_duration_floor(self):
        m.set_reduced_motion(False)
        self.assertEqual(m.duration(-10), 0)


class DetectTest(unittest.TestCase):
    def test_detect_headless_falls_back(self):
        class FakeScreen:
            def refreshRate(self):
                return 165.0

        class FakeApp:
            def primaryScreen(self):
                return FakeScreen()

        self.assertEqual(m.detect_from_app(FakeApp()), 165.0)

    def test_detect_none_app(self):
        self.assertEqual(m.detect_from_app(None), 60.0)

    def test_detect_reads_reduce_motion_setting(self):
        class S:
            def value(self, k, d=None):
                return 'true' if k == 'reduceMotion' else d
        m.set_reduced_motion(False)
        m.detect_from_app(None, settings=S())
        self.assertTrue(m.reduced_motion())


if __name__ == '__main__':
    unittest.main()
