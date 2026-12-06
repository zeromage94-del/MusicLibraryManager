import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from playback_engine import (
    EQ_BANDS_HZ, LoudnessCache, SleepTimer, StallGuard, clamp_gains, combine_filters, crossfade_gains,
    crossfade_start_ms, effective_fade_ms, eq_filter, next_index, normalization_gain, parse_loudnorm, pitch_filter,
)


class CrossfadeTests(unittest.TestCase):
    def test_equal_power(self):
        for t in (0, 0.25, 0.5, 0.75, 1):
            out, inn = crossfade_gains(t)
            self.assertAlmostEqual(out ** 2 + inn ** 2, 1.0, places=6)
        self.assertEqual(crossfade_gains(0), (1.0, 0.0))
        self.assertAlmostEqual(crossfade_gains(1)[0], 0.0, places=6)

    def test_start_point(self):
        self.assertEqual(crossfade_start_ms(200_000, 6000), 200_000 - 6000 - 400)
        self.assertEqual(crossfade_start_ms(20_000, 6000), -1)       # faixa curta
        self.assertEqual(crossfade_start_ms(200_000, 0), -1)         # desligado
        self.assertEqual(effective_fade_ms(45_000, 20_000), 15_000)  # no máximo 1/3 da faixa


class LoudnessTests(unittest.TestCase):
    STDERR = '''[Parsed_loudnorm_0 @ 0x5]
{
	"input_i" : "-8.40",
	"input_tp" : "0.20",
	"input_lra" : "5.10",
	"target_offset" : "0.00"
}'''

    def test_parse_and_gain(self):
        m = parse_loudnorm(self.STDERR)
        self.assertEqual(m['input_i'], -8.4)
        g = normalization_gain(m['input_i'], m['input_tp'])
        self.assertAlmostEqual(g, 10 ** (-5.6 / 20), places=3)        # -14 - (-8.4)
        self.assertEqual(normalization_gain(-20.0), 1.0)                # mais baixa que o alvo: não aumenta
        self.assertEqual(normalization_gain(None), 1.0)
        self.assertEqual(normalization_gain(-1.0), round(10 ** (-13 / 20), 4))
        self.assertEqual(parse_loudnorm('sem json'), {})

    def test_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / 'a.flac'
            f.write_bytes(b'x')
            c = LoudnessCache(Path(tmp) / 'l.json')
            c.put(f, {'input_i': -9.0})
            self.assertEqual(LoudnessCache(Path(tmp) / 'l.json').get(f), {'input_i': -9.0})
            f.write_bytes(b'xy')  # arquivo mudou: medição antiga não vale
            self.assertIsNone(c.get(f))


class EqPitchTests(unittest.TestCase):
    def test_eq(self):
        self.assertEqual(eq_filter([0, 0, 0, 0, 0]), '')
        f = eq_filter([6, 0, -3, 0, 20])
        self.assertTrue(f.startswith('volume=-12dB'))
        self.assertIn(f'equalizer=f={EQ_BANDS_HZ[0]}:t=q:w=1.0:g=6', f)
        self.assertIn('g=-3', f)
        self.assertIn('g=12', f)                       # limitado a +12 dB
        self.assertNotIn('f=230', f)
        self.assertEqual(clamp_gains([1]), [1.0, 0, 0, 0, 0])

    def test_pitch(self):
        self.assertEqual(pitch_filter(0), '')
        up = pitch_filter(2, 44100)
        self.assertIn('asetrate=49501', up)  # 44100 * 2^(2/12)
        self.assertIn('aresample=44100', up)
        self.assertEqual(combine_filters('', 'a', '', 'b'), 'a,b')


class SleepStallTests(unittest.TestCase):
    def test_sleep_timer(self):
        st = SleepTimer()
        st.set_minutes(1, now=100.0)
        self.assertEqual(st.volume_factor(now=120.0), 1.0)
        self.assertAlmostEqual(st.volume_factor(now=155.0), 0.5)
        self.assertTrue(st.expired(now=161.0))
        self.assertEqual(st.label(now=130.0), '0:30')
        st.set_end_of_track()
        self.assertTrue(st.active)
        self.assertEqual(st.label(), 'Fim da faixa')
        st.cancel()
        self.assertFalse(st.active)

    def test_stall_guard(self):
        g = StallGuard(stall_ms=8000, max_retries=1)
        self.assertEqual(g.action(now=0), '')
        g.on_stalled(now=10)
        self.assertEqual(g.action(now=15), '')
        self.assertEqual(g.action(now=18.5), 'reopen')
        self.assertEqual(g.action(now=27), 'skip')
        g.on_playing()
        self.assertEqual(g.action(now=40), '')

    def test_next_index(self):
        self.assertEqual(next_index(2, 3), 0)
        self.assertEqual(next_index(0, 0), -1)
        rng = random.Random(1)
        for cur in range(5):
            self.assertNotEqual(next_index(cur, 5, True, rng), cur)


if __name__ == '__main__':
    unittest.main()
