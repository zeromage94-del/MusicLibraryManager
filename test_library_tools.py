import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from library_tools import (
    QUARANTINE_DIRNAME, TrackEntry, analyze_library, core_title, file_problem, find_duplicate_groups,
    normalize_artist, orphan_cache_keys, quarantine_files, redact_secrets, split_artists, version_tags,
)

FLAC_HEAD = b'fLaC' + b'\x00' * (20 * 1024)


def _entry(path, title, artist, dur=200.0, bits=16, sr=44100, cover=True, size=1000):
    return TrackEntry(path=Path(path), title=title, artist=artist, duration=dur, bits=bits,
                      sample_rate=sr, has_cover=cover, size=size)


class NormalizationTests(unittest.TestCase):
    def test_core_title_strips_noise_but_keeps_name(self):
        self.assertEqual(core_title('Last Nite (Remastered 2011)'), 'last nite')
        self.assertEqual(core_title('Electric Feel (feat. Someone)'), 'electric feel')
        self.assertEqual(core_title('Kids - Official Video'), 'kids')
        self.assertEqual(core_title('Coração Selvagem'), 'coracao selvagem')

    def test_version_tags(self):
        self.assertEqual(version_tags('Midnight City (Live)'), frozenset({'live'}))
        self.assertEqual(version_tags('Midnight City (Remastered 2011)'), frozenset({'remaster'}))
        self.assertEqual(version_tags('Ao Vivo em SP'), frozenset({'live'}))
        self.assertEqual(version_tags('Midnight City'), frozenset())
        self.assertIn('remix', version_tags('Midnight City - Eric Prydz Remix'))

    def test_artist_normalization(self):
        self.assertEqual(split_artists('A feat. B & C, A'), ['A', 'B', 'C'])
        self.assertEqual(normalize_artist('Strokes, The'), normalize_artist('The Strokes'))
        self.assertEqual(normalize_artist('Beyoncé feat. JAY-Z'), 'beyonce')


class DuplicateTests(unittest.TestCase):
    def test_prefers_best_quality_copy(self):
        g = find_duplicate_groups([
            _entry('a/Last Nite.m4a', 'Last Nite', 'The Strokes'),
            _entry('b/Last Nite.flac', 'Last Nite (feat. Ninguém)', 'The Strokes', bits=24, sr=96000),
            _entry('c/Last Nite.flac', 'Last Nite', 'Strokes, The', bits=16),
        ])
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0].keep.path, Path('b/Last Nite.flac'))
        self.assertEqual(len(g[0].extras), 2)

    def test_versions_and_different_durations_are_not_duplicates(self):
        g = find_duplicate_groups([
            _entry('1.flac', 'Kids', 'MGMT', dur=302),
            _entry('2.flac', 'Kids (Live)', 'MGMT', dur=310),
            _entry('4.flac', 'Kids (Remastered)', 'MGMT', dur=302),
            _entry('3.flac', 'Kids', 'MGMT', dur=180),  # homônima, outra faixa
        ])
        self.assertEqual(g, [])

    def test_filename_fallback_when_untagged(self):
        g = find_duplicate_groups([
            TrackEntry(path=Path('01 - MGMT - Kids.flac')),
            TrackEntry(path=Path('MGMT - Kids.mp3')),
        ])
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0].keep.path.suffix, '.flac')


class FileIntegrityTests(unittest.TestCase):
    def test_detects_problems(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'ok.flac').write_bytes(FLAC_HEAD)
            (root / 'empty.flac').write_bytes(b'')
            (root / 'fake.flac').write_bytes(b'\x00\x00\x00 ftypM4A ' + b'\x00' * 20000)
            (root / 'song.flac.part').write_bytes(b'x' * 100)
            id3 = b'ID3\x04\x00\x00\x00\x00\x00\x0a' + b'\x00' * 10 + FLAC_HEAD
            (root / 'id3.flac').write_bytes(id3)
            self.assertEqual(file_problem(root / 'ok.flac'), '')
            self.assertEqual(file_problem(root / 'id3.flac'), '')
            self.assertIn('vazio', file_problem(root / 'empty.flac'))
            self.assertIn('FLAC inválido', file_problem(root / 'fake.flac'))
            self.assertIn('incompleto', file_problem(root / 'song.flac.part'))

    def test_analyze_and_quarantine_never_deletes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'A').mkdir()
            (root / 'A' / 'MGMT - Kids.flac').write_bytes(FLAC_HEAD)
            (root / 'MGMT - Kids.flac').write_bytes(FLAC_HEAD + b'more')
            (root / 'bad.flac').write_bytes(b'')
            cache = {'k1': str(root / 'MGMT - Kids.flac'), 'k2': str(root / 'gone.flac')}
            rep = analyze_library(root, cache, reader=lambda p: TrackEntry(path=p, size=p.stat().st_size))
            self.assertEqual(rep.scanned, 3)
            self.assertEqual(len(rep.duplicates), 1)
            self.assertEqual(rep.duplicates[0].keep.path.name, 'MGMT - Kids.flac')
            self.assertEqual(rep.duplicates[0].keep.path.parent, root)  # maior arquivo
            self.assertEqual(len(rep.problems), 1)
            self.assertEqual(rep.orphan_cache_keys, ['k2'])
            self.assertIn('Duplicatas', rep.to_text())

            movable = [x.path for x in rep.duplicates[0].extras] + [p for p, _ in rep.problems]
            moved, failed = quarantine_files(movable + [Path('/fora/da/biblioteca.flac')], root)
            self.assertEqual(len(moved), 2)
            self.assertEqual(len(failed), 1)
            for _src, dest in moved:
                self.assertTrue(dest.is_file())
                self.assertIn(QUARANTINE_DIRNAME, dest.parts)
            # Uma nova análise ignora a pasta de quarentena
            rep2 = analyze_library(root, reader=lambda p: TrackEntry(path=p, size=p.stat().st_size))
            self.assertEqual(rep2.scanned, 1)
            self.assertEqual(rep2.duplicates, [])

    def test_orphan_cache_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / 'x.flac'
            f.write_bytes(FLAC_HEAD)
            self.assertEqual(orphan_cache_keys({'a': str(f), 'b': str(Path(tmp) / 'nao.flac')}), ['b'])


class RedactionTests(unittest.TestCase):
    def test_masks_tokens(self):
        jwt = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U'
        lines = [
            f'Authorization: Bearer {jwt}',
            'access_token=abcdefgh12345678&x=1',
            '{"refresh_token": "zzzzzzzzzzzzzzzzzz"}',
            f'token salvo {jwt}',
            'senha: minhaSenhaSecreta',
        ]
        for line in lines:
            out = redact_secrets(line)
            self.assertNotIn('abcdefgh12345678', out)
            self.assertNotIn('zzzzzzzzzzzzzzzzzz', out)
            self.assertNotIn('dozjgNryP4J3', out)
            self.assertNotIn('minhaSenhaSecreta', out)
            self.assertIn('***', out)

    def test_keeps_normal_lines(self):
        line = '[2026-11-30] TRACK_OK | row=0 track="MGMT - Kids" qual=LOSSLESS mb=37.95 total_ms=6267'
        self.assertEqual(redact_secrets(line), line)


class DownloadCacheThreadSafetyTests(unittest.TestCase):
    def test_concurrent_puts_and_prune(self):
        try:
            import audio_engine
        except Exception as exc:  # numpy/soundfile ausentes no ambiente
            self.skipTest(f'audio_engine indisponível: {exc}')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = audio_engine.DownloadCache(root / 'cache.json')
            files = []
            for i in range(40):
                f = root / f'{i}.flac'
                f.write_bytes(FLAC_HEAD)
                files.append(f)
            threads = [threading.Thread(target=cache.put, args=(f'k{i}', f)) for i, f in enumerate(files)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(len(audio_engine.DownloadCache(root / 'cache.json').data), 40)
            self.assertEqual(list(root.glob('*.tmp')), [])
            files[0].unlink()
            self.assertEqual(cache.prune_missing(), 1)
            self.assertIsNone(cache.has_valid('k0'))


class LrclibPickTests(unittest.TestCase):
    ROWS = [
        {'trackName': 'Kids', 'artistName': 'MGMT', 'duration': 180, 'syncedLyrics': '[00:01.00] errada', 'plainLyrics': 'x'},
        {'trackName': 'Kids', 'artistName': 'MGMT', 'duration': 302, 'syncedLyrics': '', 'plainLyrics': 'plain certa'},
        {'trackName': 'Kids', 'artistName': 'MGMT', 'duration': 303, 'syncedLyrics': '[00:01.00] sincronizada certa'},
    ]

    def test_duration_filter_and_prefers_synced(self):
        from library_tools import pick_best_lrclib_lyrics
        self.assertEqual(pick_best_lrclib_lyrics(self.ROWS, 'Kids', 'MGMT', 302), '[00:01.00] sincronizada certa')
        self.assertEqual(pick_best_lrclib_lyrics(self.ROWS, 'Kids', 'MGMT', 500), '')

    def test_without_duration_uses_similarity(self):
        from library_tools import pick_best_lrclib_lyrics
        rows = [{'trackName': 'Outra', 'artistName': 'X', 'syncedLyrics': '[00:01.00] outra'},
                {'trackName': 'Kids', 'artistName': 'MGMT', 'syncedLyrics': '[00:01.00] certa'}]
        self.assertEqual(pick_best_lrclib_lyrics(rows, 'Kids', 'MGMT'), '[00:01.00] certa')
        self.assertEqual(pick_best_lrclib_lyrics([], 'Kids', 'MGMT'), '')


class PreDownloadDedupeTests(unittest.TestCase):
    def _index(self, entries):
        from library_tools import LibraryIndex
        idx = LibraryIndex()
        for e in entries:
            idx.entries[str(e.path)] = e
        idx._rebuild()
        return idx

    def test_plan_skip_upgrade_download_and_versions(self):
        from library_tools import plan_downloads
        flac16 = _entry('/m/MGMT - Kids.flac', 'Kids', 'MGMT', dur=302, bits=16, sr=44100)
        flac16.isrc = 'USSM10703620'
        mp3 = _entry('/m/Strokes - Last Nite.mp3', 'Last Nite', 'The Strokes', dur=197, bits=0, sr=44100)
        idx = self._index([flac16, mp3])
        tracks = [
            {'title': 'Kids', 'artist': 'MGMT', 'duration_s': 303, 'quality': 'LOSSLESS'},
            {'title': 'Kids', 'artist': 'MGMT', 'duration_s': 303, 'quality': 'HI_RES_LOSSLESS'},
            {'title': 'Last Nite', 'artist': 'Strokes, The', 'duration_s': 197, 'quality': 'LOSSLESS'},
            {'title': 'Kids (Live)', 'artist': 'MGMT', 'duration_s': 330, 'quality': 'LOSSLESS'},
            {'title': 'Kids (Remastered)', 'artist': 'MGMT', 'duration_s': 302, 'quality': 'LOSSLESS'},
            {'title': 'Qualquer Nome', 'artist': 'Outro', 'isrc': 'ussm10703620', 'quality': 'LOSSLESS'},
            {'name': 'Kids', 'artists': ['MGMT'], 'duration': 302000},
        ]
        acts = [d.action for d in plan_downloads(tracks, idx, 'max')]
        self.assertEqual(acts, ['skip', 'upgrade', 'upgrade', 'download', 'download', 'skip', 'skip'])
        self.assertEqual([d.action for d in plan_downloads(tracks[:2], idx, 'high')], ['skip', 'skip'])

    def test_feat_and_accents(self):
        from library_tools import plan_downloads
        e = _entry('/m/x.flac', 'Coração (feat. Ana)', 'Beyoncé & Jay-Z', dur=200)
        idx = self._index([e])
        tr = {'title': 'Coracao', 'artist': 'Beyonce', 'duration_s': 201, 'quality': 'LOSSLESS'}
        self.assertEqual(plan_downloads([tr], idx, 'max')[0].action, 'skip')

    def test_incremental_refresh_and_cache(self):
        from library_tools import LibraryIndex
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'lib'
            root.mkdir()
            (root / 'MGMT - Kids.flac').write_bytes(FLAC_HEAD)
            (root / 'broken.flac').write_bytes(b'')
            reads = []
            reader = lambda p: (reads.append(p.name), TrackEntry(path=p, size=p.stat().st_size))[1]
            cache = Path(tmp) / 'index.json'
            idx = LibraryIndex(cache, reader=reader)
            st = idx.refresh([root])
            self.assertEqual((st['files'], st['added']), (1, 2))
            idx.save()
            idx2 = LibraryIndex(cache, reader=reader)
            reads.clear()
            st2 = idx2.refresh([root])
            self.assertEqual(reads, [])                      # nada mudou: zero leituras
            self.assertEqual(st2['files'], 1)
            self.assertIsNotNone(idx2.find('Kids', 'MGMT'))
            (root / 'MGMT - Kids.flac').unlink()
            self.assertEqual(idx2.refresh([root])['removed'], 1)
            self.assertIsNone(idx2.find('Kids', 'MGMT'))


if __name__ == '__main__':
    unittest.main()
