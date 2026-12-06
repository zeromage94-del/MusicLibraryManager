import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lyrics_engine import (
    INSTRUMENTAL_MARK, LINE_LEAD_MS, LyricsCache, LyricsClock, active_index, format_offset,
    parse_lyrics, track_cache_key,
)


class ParseTests(unittest.TestCase):
    def test_basic_and_multi_timestamp(self):
        lyr = parse_lyrics('[ti:Song]\n[ar:Artist]\n[00:01.50]Hello\n[00:03.00][00:10.250]Chorus\n[00:05.5]World')
        self.assertTrue(lyr.synced)
        self.assertEqual([(l.time_ms, l.text) for l in lyr.lines],
                         [(1500, 'Hello'), (3000, 'Chorus'), (5500, 'World'), (10250, 'Chorus')])
        self.assertEqual(lyr.meta['ti'], 'Song')

    def test_offset_tag_and_songwriters(self):
        lyr = parse_lyrics('[offset:+300]\n[au:Ana, Bia]\n[00:01.00]Written by: Caio / Duda\n[00:02.00]Linha')
        self.assertEqual(lyr.offset_ms, 300)
        self.assertEqual(lyr.songwriters, ['Ana', 'Bia', 'Caio', 'Duda'])
        self.assertEqual([l.text for l in lyr.lines], ['Linha'])

    def test_verse_starting_with_letra_is_kept(self):
        lyr = parse_lyrics('[00:01.00]Letra de amor que eu fiz')
        self.assertEqual(lyr.lines[0].text, 'Letra de amor que eu fiz')

    def test_enhanced_word_timing(self):
        lyr = parse_lyrics('[00:10.00]<00:10.00>Eu <00:10.50>te <00:11.00>amo')
        self.assertTrue(lyr.word_synced)
        line = [l for l in lyr.lines if not l.instrumental][0]
        self.assertEqual(line.text, 'Eu te amo')
        self.assertEqual([w.start_ms for w in line.words], [10000, 10500, 11000])

    def test_instrumental_gaps(self):
        lyr = parse_lyrics('[00:08.00]Primeiro\n[00:09.00]\n[00:20.00]Depois do solo\n[00:22.00]Fim', duration_ms=40000)
        texts = [l.text for l in lyr.lines]
        self.assertEqual(texts[0], INSTRUMENTAL_MARK)          # introdução: 8 s - 1 s >= 5 s
        self.assertEqual(texts[2], INSTRUMENTAL_MARK)          # pausa marcada [00:09.00] até 20 s
        self.assertEqual(texts[-2:], ['Fim', INSTRUMENTAL_MARK])  # final instrumental: 40 s - 24,5 s
        short = parse_lyrics('[00:03.00]A\n[00:15.00]B')        # pausa sem linha vazia não vira instrumental
        self.assertEqual([l.text for l in short.lines], ['A', 'B'])

    def test_plain_text(self):
        lyr = parse_lyrics('Linha um\n\nLinha dois')
        self.assertFalse(lyr.synced)
        self.assertEqual([(l.time_ms, l.text) for l in lyr.lines], [(-1, 'Linha um'), (-1, 'Linha dois')])
        self.assertEqual(parse_lyrics('').lines, [])


class ActiveIndexTests(unittest.TestCase):
    def test_lead_and_offsets(self):
        times = [1000, 3000, 5000]
        self.assertEqual(active_index(times, 0), -1)
        self.assertEqual(active_index(times, 1000 - LINE_LEAD_MS), 0)   # acende um pouco antes
        self.assertEqual(active_index(times, 2950), 1)
        self.assertEqual(active_index(times, 2000, user_offset_ms=1000), 1)
        self.assertEqual(active_index(times, 4000, user_offset_ms=-1500), 0)
        self.assertEqual(active_index(times, 99999), 2)
        self.assertEqual(active_index([-1, -1], 5000), -1)


class ClockTests(unittest.TestCase):
    def setUp(self):
        self.t = [100.0]
        self.clock = LyricsClock(now=lambda: self.t[0])

    def test_projects_between_updates_and_pauses(self):
        self.clock.set_playing(True, 10000)
        self.t[0] += 0.2
        self.assertEqual(self.clock.position(), 10200)
        self.clock.set_playing(False)
        self.t[0] += 5
        self.assertEqual(self.clock.position(), 10200)   # pausado não anda
        self.clock.set_playing(True)
        self.t[0] += 0.1
        self.assertEqual(self.clock.position(), 10300)   # retoma sem perder sincronia

    def test_small_drift_corrected_large_drift_snaps(self):
        self.clock.set_playing(True, 0)
        self.t[0] += 1.0
        self.assertEqual(self.clock.update(1100), 1050)  # metade da deriva de 100 ms
        self.assertEqual(self.clock.update(30000), 30000)  # seek: pula
        self.assertEqual(self.clock.update(2000), 2000)    # seek para trás: pula


class CacheTests(unittest.TestCase):
    def test_cache_and_offset(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = LyricsCache(Path(tmp), max_entries=2)
            k1 = track_cache_key('Kids', 'MGMT', 302)
            self.assertEqual(k1, track_cache_key('kids', 'mgmt', 303))
            self.assertNotEqual(k1, track_cache_key('Kids', 'MGMT', 302, track_id='123'))
            c.put(k1, '[00:01.00]oi', 'lrclib')
            c.set_offset(k1, -400)
            self.assertEqual(c.get(k1), '[00:01.00]oi')
            self.assertEqual(c.get_offset(k1), -400)
            c.put('aa1', 'x')
            c.put('bb2', 'y')
            self.assertLessEqual(len(list(Path(tmp).glob('*/*.json'))), 2)
            self.assertEqual(c.get('nao-existe'), '')

    def test_format_offset(self):
        self.assertEqual(format_offset(0), 'Sincronia original')
        self.assertEqual(format_offset(500), '+0.5 s')
        self.assertEqual(format_offset(-1200), '−1.2 s')


if __name__ == '__main__':
    unittest.main()
