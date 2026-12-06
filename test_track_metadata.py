"""Testes reais de leitura/gravação/recuperação de metadados (arquivos gerados pelo ffmpeg)."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import track_metadata as tm

FFMPEG = shutil.which('ffmpeg')

# JPEG 1x1 válido
JPEG = bytes.fromhex(
    'ffd8ffe000104a46494600010100000100010000ffdb004300080606070605080707070909080a0c140d0c0b0b0c1912130f'
    '141d1a1f1e1d1a1c1c20242e2720222c231c1c2837292c30313434341f27393d38323c2e333432ffc0000b080001000101011100'
    'ffc4001f0000010501010101010100000000000000000102030405060708090a0bffc400b5100002010303020403050504040000'
    '017d01020300041105122131410613516107227114328191a1082342b1c11552d1f02433627282090a161718191a25262728292a'
    '3435363738393a434445464748494a535455565758595a636465666768696a737475767778797a838485868788898a9293949596'
    '9798999aa2a3a4a5a6a7a8a9aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae1e2e3e4e5e6e7e8e9eaf1f2'
    'f3f4f5f6f7f8f9faffda0008010100003f00fbd3ffd9'
)

FORMATS = {
    '.flac': ['-c:a', 'flac', '-sample_fmt', 's32', '-ar', '96000'],
    '.mp3': ['-c:a', 'libmp3lame', '-b:a', '128k'],
    '.m4a': ['-c:a', 'aac', '-b:a', '128k'],
    '.opus': ['-c:a', 'libopus', '-b:a', '64k'],
    '.ogg': ['-c:a', 'libvorbis', '-q:a', '2'],
}


def make_audio(path: Path, args: list[str], seconds: float = 2.0) -> None:
    subprocess.run([FFMPEG, '-v', 'error', '-y', '-f', 'lavfi', '-i', f'sine=frequency=440:duration={seconds}',
                    '-map_metadata', '-1', *args, str(path)], check=True)


@unittest.skipUnless(FFMPEG, 'ffmpeg ausente')
class ReadWriteRoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_every_format_round_trip(self):
        meta = {
            'title': 'Song (feat. Guest) - 2011 Remaster', 'artist': 'Main, Guest', 'artists': ['Main', 'Guest'],
            'album': 'The Album', 'album_artist': 'Main', 'date': '2011-05-02', 'track_number': '3',
            'track_total': '12', 'disc_number': '1', 'disc_total': '2', 'genre': 'Rock', 'isrc': 'us-abc-11-23456',
        }
        for ext, args in FORMATS.items():
            with self.subTest(ext=ext):
                f = self.tmp / f'a{ext}'
                make_audio(f, args)
                before = f.read_bytes()
                empty = tm.read_track_metadata(f)
                self.assertEqual(empty['title'], '')
                self.assertFalse(empty['has_cover'])
                written = tm.write_track_metadata(f, meta, JPEG)
                self.assertIn('cover', written)
                got = tm.read_track_metadata(f)
                self.assertEqual(got['title'], meta['title'])
                self.assertEqual(got['artists'], ['Main', 'Guest'])
                self.assertEqual(got['album'], 'The Album')
                self.assertEqual(got['album_artist'], 'Main')
                self.assertEqual(got['year'], '2011')
                self.assertEqual(got['track_number'], '3')
                self.assertEqual(got['track_total'], '12')
                self.assertEqual(got['disc_number'], '1')
                self.assertEqual(got['genre'], 'Rock')
                self.assertEqual(got['isrc'], 'USABC1123456')
                self.assertTrue(got['has_cover'])
                self.assertIn('Guest', got['featured'])
                self.assertEqual(got['version'].lower(), '2011 remaster')
                self.assertGreater(got['duration'], 1.5)
                self.assertFalse(got['error'])
                # áudio não foi recodificado: o tamanho só cresce pelas tags, nunca encolhe drasticamente
                self.assertGreaterEqual(len(f.read_bytes()), len(before) - 64)

    def test_flac_technical_fields_are_real(self):
        f = self.tmp / 'hi.flac'
        make_audio(f, FORMATS['.flac'])
        got = tm.read_track_metadata(f)
        self.assertEqual(got['codec'], 'FLAC')
        self.assertEqual(got['sample_rate'], 96000)
        self.assertEqual(got['bit_depth'], 24)
        self.assertTrue(got['lossless'])
        self.assertIn('Hi-Res', got['quality'])
        mp3 = self.tmp / 'lo.mp3'
        make_audio(mp3, FORMATS['.mp3'])
        q = tm.read_track_metadata(mp3)
        self.assertFalse(q['lossless'])
        self.assertIn('com perdas', q['quality'])

    def test_fill_only_never_erases_or_overwrites(self):
        f = self.tmp / 'k.m4a'
        make_audio(f, FORMATS['.m4a'])
        tm.write_track_metadata(f, {'title': 'Original', 'artist': 'A'})
        written = tm.write_track_metadata(f, {'title': 'Other', 'artist': '', 'album': 'Alb'})
        self.assertEqual(written, ['album'])
        got = tm.read_track_metadata(f)
        self.assertEqual(got['title'], 'Original')
        self.assertEqual(got['artist'], 'A')
        tm.write_track_metadata(f, {'title': 'Fixed'}, overwrite={'title'})
        self.assertEqual(tm.read_track_metadata(f)['title'], 'Fixed')

    def test_invalid_isrc_is_not_written(self):
        f = self.tmp / 'i.flac'
        make_audio(f, FORMATS['.flac'])
        tm.write_track_metadata(f, {'title': 'x', 'isrc': 'nope'})
        self.assertEqual(tm.read_track_metadata(f)['isrc'], '')

    def test_corrupt_file_reports_error(self):
        f = self.tmp / 'bad.flac'
        f.write_bytes(b'not audio at all' * 10)
        got = tm.read_track_metadata(f)
        self.assertTrue(got['error'])
        with self.assertRaises(Exception):
            tm.write_track_metadata(f, {'title': 'x'})

    def test_sidecar_lrc_detected_as_synced(self):
        f = self.tmp / 'l.mp3'
        make_audio(f, FORMATS['.mp3'])
        f.with_suffix('.lrc').write_text('[00:01.00] linha', encoding='utf-8')
        got = tm.read_track_metadata(f)
        self.assertTrue(got['lyrics_synced'])
        self.assertEqual(got['lyrics_source'], 'arquivo .lrc')


class ImporterConversion(unittest.TestCase):
    def test_youtube_playlist_title_is_not_album(self):
        m = tm.meta_from_track_dict({'title': 'T', 'artist': 'A', 'album': 'Minha Playlist', 'album_is_playlist': True})
        self.assertEqual(m['album'], '')

    def test_spotify_fields(self):
        m = tm.meta_from_track_dict({'title': 'T', 'artist': 'A, B', 'album': 'Alb', 'isrc': 'brabc2400001',
                                     'release_date': '2024-01-05', 'track_number': 4, 'disc_number': 1,
                                     'cover_big': 'https://i.scdn.co/x'})
        self.assertEqual(m['artists'], ['A', 'B'])
        self.assertEqual(m['isrc'], 'BRABC2400001')
        self.assertEqual(m['track_number'], '4')
        self.assertEqual(m['cover_url'], 'https://i.scdn.co/x')

    def test_filename_guess(self):
        self.assertEqual(tm.guess_from_filename(Path('07 - Artista X - Música Y.flac')),
                         {'artist': 'Artista X', 'title': 'Música Y'})
        self.assertEqual(tm.guess_from_filename(Path('sem_padrao.mp3')), {})


def fake_getter(responses: dict):
    calls = []

    def getter(url, params=None, timeout=10, **_kw):
        calls.append((url, params))
        for key, val in responses.items():
            if key in url:
                return ('application/json', json.dumps(val).encode() if not isinstance(val, bytes) else val)
        raise OSError('offline')
    getter.calls = calls
    return getter


REC = {
    'id': 'rec1', 'title': 'Song', 'length': 2000,
    'artist-credit': [{'name': 'Main'}], 'isrcs': ['USABC1123456'],
    'tags': [{'name': 'rock', 'count': 3}],
    'releases': [
        {'id': 'comp', 'title': 'Greatest Hits', 'status': 'Official', 'date': '2015',
         'release-group': {'primary-type': 'Album', 'secondary-types': ['Compilation']}},
        {'id': 'orig', 'title': 'The Album', 'status': 'Official', 'date': '2011-05-02',
         'release-group': {'primary-type': 'Album'},
         'media': [{'position': 1, 'track-count': 12, 'track': [{'number': '3'}]}]},
    ],
}


class MusicBrainzLookup(unittest.TestCase):
    def test_isrc_lookup_prefers_original_album(self):
        g = fake_getter({'isrc/USABC1123456': {'recordings': [REC]}})
        out = tm.lookup_musicbrainz({'isrc': 'USABC1123456'}, 2.0, getter=g)
        self.assertEqual(out['album'], 'The Album')
        self.assertEqual(out['track_number'], '3')
        self.assertEqual(out['match'], 'isrc')
        self.assertEqual(out['genre'], 'Rock')

    def test_search_rejects_other_versions_and_durations(self):
        live = dict(REC, title='Song (Live)', score=100)
        far = dict(REC, length=300000, score=100)
        g = fake_getter({'/recording': {'recordings': [live, far]}})
        self.assertEqual(tm.lookup_musicbrainz({'title': 'Song', 'artist': 'Main'}, 2.0, getter=g), {})
        good = dict(REC, score=100)
        g2 = fake_getter({'/recording': {'recordings': [live, good]}})
        self.assertEqual(tm.lookup_musicbrainz({'title': 'Song', 'artist': 'Main'}, 2.0, getter=g2)['album'], 'The Album')


@unittest.skipUnless(FFMPEG, 'ffmpeg ausente')
class Recovery(unittest.TestCase):
    def test_recover_old_download_without_redownload(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            f = tmp / '03 - Main - Song.flac'
            make_audio(f, FORMATS['.flac'])
            audio_md5_before = subprocess.run([FFMPEG, '-v', 'error', '-i', str(f), '-map', '0:a', '-f', 'md5', '-'],
                                              capture_output=True, text=True).stdout
            g = fake_getter({'/recording': {'recordings': [dict(REC, score=100)]},
                             'coverartarchive.org/release/orig': JPEG})
            res = tm.recover_file_metadata(f, getter=g)
            self.assertFalse(res['error'])
            self.assertIn('MusicBrainz', res['source'])
            got = tm.read_track_metadata(f)
            self.assertEqual((got['title'], got['artist'], got['album'], got['isrc']),
                             ('Song', 'Main', 'The Album', 'USABC1123456'))
            self.assertTrue(got['has_cover'])
            audio_md5_after = subprocess.run([FFMPEG, '-v', 'error', '-i', str(f), '-map', '0:a', '-f', 'md5', '-'],
                                             capture_output=True, text=True).stdout
            self.assertEqual(audio_md5_before, audio_md5_after)  # áudio intacto
            # segunda passada: nada a fazer além do que falta
            again = tm.recover_file_metadata(f, getter=fake_getter({}))
            self.assertNotIn('title', again['written'])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_offline_recovery_uses_saved_data_only(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            f = tmp / 'x.m4a'
            make_audio(f, FORMATS['.m4a'])
            res = tm.recover_file_metadata(f, {'title': 'T', 'artist': 'A', 'album': 'Alb', 'isrc': 'USABC1123456'},
                                           online=False)
            self.assertEqual(set(res['written']), {'title', 'artist', 'album', 'isrc'})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()


@unittest.skipUnless(FFMPEG, 'ffmpeg ausente')
class DownloadTagging(unittest.TestCase):
    def test_spotify_search_download_gets_source_metadata(self):
        from unittest.mock import patch
        import tidal_engine
        tmp = Path(tempfile.mkdtemp())
        try:
            for ext in ('.m4a', '.opus', '.mp3'):
                with self.subTest(ext=ext):
                    f = tmp / f'yt{ext}'
                    make_audio(f, FORMATS[ext])
                    # o que o yt-dlp grava: dados do vídeo
                    tm.write_track_metadata(f, {'title': 'Artist - Song (Official Video)', 'artist': 'ArtistVEVO'},
                                            b'\x89PNG\r\n\x1a\n' + b'\x00' * 40)
                    track = {'title': 'Song', 'artist': 'Artist, Guest', 'album': 'Real Album', 'isrc': 'USABC1123456',
                             'release_date': '2020-02-02', 'track_number': 5, 'disc_number': 1, 'index': 17,
                             'cover_big': 'https://i.scdn.co/image/x'}
                    with patch('track_metadata.fetch_cover_bytes', return_value=JPEG):
                        tidal_engine._tag_spotify_local_file(f, track)
                    got = tm.read_track_metadata(f)
                    self.assertEqual(got['title'], 'Song')
                    self.assertEqual(got['artists'], ['Artist', 'Guest'])
                    self.assertEqual(got['album'], 'Real Album')
                    self.assertEqual(got['isrc'], 'USABC1123456')
                    self.assertEqual(got['year'], '2020')
                    self.assertEqual(got['track_number'], '5')  # número no álbum, não a posição 17 da playlist
                    from audio_engine import extract_embedded_cover_bytes
                    self.assertEqual(extract_embedded_cover_bytes(f), JPEG)  # capa do álbum substituiu a miniatura
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_youtube_preview_playlist_name_never_becomes_album(self):
        from unittest.mock import patch
        import tidal_engine
        tmp = Path(tempfile.mkdtemp())
        try:
            f = tmp / 'y.m4a'
            make_audio(f, FORMATS['.m4a'])
            tm.write_track_metadata(f, {'album': 'Album From YT Music'})
            with patch('track_metadata.fetch_cover_bytes', return_value=b''):
                tidal_engine._tag_spotify_local_file(f, {'title': 'S', 'artist': 'A', 'album': 'Minha Playlist',
                                                         'album_is_playlist': True})
            self.assertEqual(tm.read_track_metadata(f)['album'], 'Album From YT Music')
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
