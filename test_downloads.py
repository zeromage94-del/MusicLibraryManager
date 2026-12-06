"""Automated tests for TIDAL FLAC (tiddl) and Spotify high-quality (spotDL) workflows."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np
import soundfile as sf
from mutagen.flac import FLAC

import app as mlm_app
from flac_matcher import flac_information
from playlist_api import can_submit_url


class DownloadConfigAndCliTests(unittest.TestCase):
    def test_tidal_url_normalization(self):
        cases = {
            'https://tidal.com/browse/track/103805726/u?si=abc': 'https://listen.tidal.com/track/103805726',
            'https://listen.tidal.com/view/album/103805723/': 'https://listen.tidal.com/album/103805723',
            'https://tidal.com/playlist/37i9dQZF1E8?foo=bar': 'https://listen.tidal.com/playlist/37i9dQZF1E8',
            'https://tidal.com/mix/0123abcd': 'https://listen.tidal.com/mix/0123abcd',
        }
        for raw, expected in cases.items():
            self.assertEqual(mlm_app.normalize_tidal_url(raw), expected)

    def test_tidal_quality_mapping_v2_and_v3(self):
        self.assertEqual(mlm_app.tiddl_quality_arg('max', 2), 'master')
        self.assertEqual(mlm_app.tiddl_quality_arg('high', 2), 'high')
        self.assertEqual(mlm_app.tiddl_quality_arg('max', 3), 'max')
        self.assertEqual(mlm_app.tiddl_quality_arg('high', 3), 'high')

    def test_tiddl_v2_config_preserves_auth_and_sets_flac_quality(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / 'tiddl_cfg'
            music_dir = Path(tmp) / 'TIDAL'
            cfg_dir.mkdir()
            (cfg_dir / 'tiddl.json').write_text(
                json.dumps({'auth': {'token': 'keep-token', 'refresh_token': 'keep-refresh', 'expires': 9999999999, 'user_id': '42', 'country_code': 'BR'}}),
                encoding='utf-8',
            )
            mlm_app.write_tiddl_config(cfg_dir, music_dir, 'max', True, major=2)
            saved = json.loads((cfg_dir / 'tiddl.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['auth']['token'], 'keep-token')
            self.assertEqual(saved['download']['quality'], 'master')
            self.assertEqual(saved['download']['path'], str(music_dir))
            self.assertTrue(saved['download']['save_playlist_m3u'])
            self.assertTrue(saved['cover']['save'])

    def test_tiddl_v3_config_writes_toml(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / 'tiddl_cfg'
            music_dir = Path(tmp) / 'TIDAL'
            mlm_app.write_tiddl_config(cfg_dir, music_dir, 'max', True, major=3)
            toml_text = (cfg_dir / 'config.toml').read_text(encoding='utf-8')
            self.assertIn('track_quality = "max"', toml_text)
            self.assertIn('save = true', toml_text)

    def test_tiddl_cli_args_v2_and_v3(self):
        music_dir = Path('C:/Music/TIDAL')
        v2_args = mlm_app.build_tiddl_download_args('https://tidal.com/browse/album/103805723/u', 'max', music_dir, major=2)
        self.assertEqual(v2_args[:4], ['url', 'https://listen.tidal.com/album/103805723', 'download', '--quality'])
        self.assertIn('master', v2_args)
        self.assertIn('--path', v2_args)

        v3_args = mlm_app.build_tiddl_download_args('https://tidal.com/browse/album/103805723/u', 'max', music_dir, major=3)
        self.assertEqual(v3_args, ['download', 'url', 'https://listen.tidal.com/album/103805723', '--quality', 'max'])

    def test_installed_tiddl_accepts_generated_config_and_cli_syntax(self):
        tiddl_bin = mlm_app.executable('tiddl')
        if not tiddl_bin:
            self.skipTest('tiddl executable not installed in environment')
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / 'tiddl_cfg'
            music_dir = Path(tmp) / 'TIDAL'
            major = mlm_app.detect_tiddl_major(tiddl_bin)
            mlm_app.write_tiddl_config(cfg_dir, music_dir, 'max', True, major=major)
            env = os.environ.copy()
            env['TIDDL_PATH'] = str(cfg_dir)
            env['PYTHONIOENCODING'] = 'utf-8'
            args = mlm_app.build_tiddl_download_args('https://tidal.com/track/103805726', 'max', music_dir, major=major)
            proc = subprocess.run([tiddl_bin, *args, '--help'], capture_output=True, text=True, env=env, timeout=15, errors='replace')
            self.assertEqual(proc.returncode, 0, proc.stdout + '\n' + proc.stderr)
            self.assertIn('--quality', proc.stdout)

    def test_spotdl_high_quality_args(self):
        url = 'https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC'
        m4a_args = mlm_app.build_spotdl_download_args(url, 'm4a_raw', ffmpeg_path='C:/ffmpeg/ffmpeg.exe', threads=8)
        self.assertIn('--format', m4a_args)
        self.assertEqual(m4a_args[m4a_args.index('--format') + 1], 'm4a')
        self.assertEqual(m4a_args[m4a_args.index('--bitrate') + 1], 'disable')
        self.assertEqual(m4a_args[m4a_args.index('--threads') + 1], '8')
        self.assertIn('--preload', m4a_args)
        self.assertIn('--yt-dlp-args', m4a_args)
        self.assertIn('--concurrent-fragments 4', m4a_args[m4a_args.index('--yt-dlp-args') + 1])
        self.assertEqual(m4a_args[m4a_args.index('--ffmpeg') + 1], 'C:/ffmpeg/ffmpeg.exe')
        self.assertIn('youtube-music', m4a_args)
        self.assertIn('bandcamp', m4a_args)
        self.assertIn('soundcloud', m4a_args)

        mp3_args = mlm_app.build_spotdl_download_args(url, 'mp3_320', threads=12)
        self.assertEqual(mp3_args[mp3_args.index('--format') + 1], 'mp3')
        self.assertEqual(mp3_args[mp3_args.index('--bitrate') + 1], '320k')
        self.assertEqual(mp3_args[mp3_args.index('--threads') + 1], '12')

        opus_args = mlm_app.build_spotdl_download_args(url, 'opus_raw')
        self.assertEqual(opus_args[opus_args.index('--format') + 1], 'opus')
        self.assertEqual(opus_args[opus_args.index('--bitrate') + 1], 'disable')

    def test_ytdlp_and_streamrip_multisource_args(self):
        bc_args = mlm_app.build_ytdlp_download_args('https://artist.bandcamp.com/album/demo', 'Bandcamp', 'm4a_raw', 'C:/ffmpeg/ffmpeg.exe')
        self.assertIn('flac/bestaudio/best', bc_args)
        self.assertIn('--embed-thumbnail', bc_args)
        self.assertIn('-N', bc_args)

        ytm_args = mlm_app.build_ytdlp_download_args('https://music.youtube.com/playlist?list=PL123', 'YouTube Music', 'mp3_320', 'C:/ffmpeg/ffmpeg.exe')
        self.assertIn('--audio-format', ytm_args)
        self.assertEqual(ytm_args[ytm_args.index('--audio-format') + 1], 'mp3')

        rip_args = mlm_app.build_streamrip_download_args('https://play.qobuz.com/album/abc', Path('C:/Music/Qobuz'))
        self.assertEqual(rip_args, ['-f', str(Path('C:/Music/Qobuz')), '-q', '4', 'url', 'https://play.qobuz.com/album/abc'])

    def test_tidal_login_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp)
            with patch.object(Path, 'home', return_value=cfg_dir):
                self.assertFalse(mlm_app.is_tidal_logged_in(cfg_dir))
                (cfg_dir / 'tiddl.json').write_text(json.dumps({'auth': {'token': 'abc123'}}), encoding='utf-8')
                self.assertTrue(mlm_app.is_tidal_logged_in(cfg_dir))

    def test_tidal_token_parse_save_validate_and_clear(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        raw_parsed = mlm_app.parse_tidal_token_payload('Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.testtoken')
        self.assertEqual(raw_parsed['token'], 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.testtoken')

        json_parsed = mlm_app.parse_tidal_token_payload(json.dumps({
            'auth': {'token': 'tok_v2', 'refresh_token': 'ref_v2', 'user_id': '99', 'country_code': 'br'}
        }))
        self.assertEqual((json_parsed['token'], json_parsed['refresh_token'], json_parsed['country_code']), ('tok_v2', 'ref_v2', 'BR'))

        with self.assertRaises(ValueError):
            mlm_app.parse_tidal_token_payload('short')

        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / 'tiddl'
            music_dir = Path(tmp) / 'TIDAL'
            saved = mlm_app.save_tidal_token(
                cfg_dir, music_dir,
                'Bearer tok_abc1234567890', 'ref_xyz', '777', 'BR',
                quality='max', covers=True, threads=8,
            )
            self.assertEqual(saved['token'], 'tok_abc1234567890')
            self.assertEqual(saved['country_code'], 'BR')
            v2 = json.loads((cfg_dir / 'tiddl.json').read_text(encoding='utf-8'))
            v3 = json.loads((cfg_dir / 'auth.json').read_text(encoding='utf-8'))
            self.assertEqual(v2['auth']['token'], 'tok_abc1234567890')
            self.assertEqual(v3['token'], 'tok_abc1234567890')
            self.assertEqual(v2['download']['threads'], 8)
            info = mlm_app.read_tidal_token_info(cfg_dir)
            self.assertTrue(info['connected'])
            self.assertEqual(info['user_id'], '777')

            with patch.object(Path, 'home', return_value=Path(tmp)):
                mlm_app.clear_tidal_token(cfg_dir)
                self.assertFalse(mlm_app.is_tidal_logged_in(cfg_dir))

        class SessionHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_GET(self):
                if self.headers.get('Authorization') == 'Bearer valid-tok-1234567890':
                    body = json.dumps({'sessionId': 's1', 'userId': 12345, 'countryCode': 'BR'}).encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(401)
                    self.end_headers()

        srv = ThreadingHTTPServer(('127.0.0.1', 0), SessionHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            real_urlopen = mlm_app.urlopen
            def fake_urlopen(req, timeout=10):
                req.full_url = f'http://127.0.0.1:{srv.server_port}/v1/sessions'
                return real_urlopen(req, timeout=timeout)

            with patch.object(mlm_app, 'urlopen', side_effect=fake_urlopen):
                res = mlm_app.validate_tidal_access_token('valid-tok-1234567890')
                self.assertEqual(res['user_id'], '12345')
                self.assertEqual(res['country_code'], 'BR')
                with self.assertRaises(ValueError):
                    mlm_app.validate_tidal_access_token('bad-tok-1234567890')
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_download_policy_and_flac_audit(self):
        tidal_track = 'https://tidal.com/track/103805726'
        spotify_track = 'https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC'
        self.assertEqual(can_submit_url(tidal_track, lossless_only=True)[0], 'TIDAL')
        self.assertEqual(can_submit_url(spotify_track, lossless_only=True)[0], '')
        self.assertEqual(can_submit_url(spotify_track, lossless_only=False)[0], 'Spotify')

        with tempfile.TemporaryDirectory() as tmp:
            flac_file = Path(tmp) / 'tidal_track.flac'
            sf.write(str(flac_file), np.zeros((44100, 2)), 44100, subtype='PCM_24', format='FLAC')
            tags = FLAC(flac_file)
            tags['title'] = ['Hi-Res Song']
            tags['artist'] = ['TIDAL Artist']
            tags['album'] = ['Master Album']
            tags.save()

            title, fmt, quality, _ = mlm_app.flac_audit(flac_file)
            self.assertEqual(title, 'Hi-Res Song')
            self.assertEqual(fmt, 'FLAC')
            self.assertIn('24 bits', quality)
            self.assertIn('44.1 kHz', quality)
            info = flac_information(flac_file)
            self.assertIsNotNone(info)
            self.assertEqual(info['bits'], 24)

    def test_gui_queue_prepares_tidal_and_spotify_jobs(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication, QMessageBox
        qt_app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(qt_app)

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {'APPDATA': tmp}):
                old_fmt = QSettings.defaultFormat()
                QSettings.setDefaultFormat(QSettings.IniFormat)
                QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, tmp)
                win = None
                try:
                    with patch.object(QMessageBox, 'warning', side_effect=AssertionError('Unexpected warning')), \
                         patch.object(QMessageBox, 'information', side_effect=AssertionError('Unexpected info')):
                        win = mlm_app.MainWindow()
                        win.path_box.setText(tmp)
                        win.download_policy.setCurrentIndex(win.download_policy.findData('auto'))
                        win.concurrent_combo.setCurrentIndex(win.concurrent_combo.findData(2))
                        win.quality.setCurrentIndex(win.quality.findData('max'))
                        win.spotify_quality.setCurrentIndex(win.spotify_quality.findData('m4a_raw'))
                        win.links.setPlainText(
                            'https://tidal.com/track/103805726\n'
                            'https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC'
                        )
                        with patch.object(win, '_start_next') as start_mock:
                            win.add_jobs()
                            start_mock.assert_called_once()
                        self.assertEqual(len(win.queue), 2)
                        self.assertEqual(win.queue[0][0], 'TIDAL')
                        self.assertEqual(win.queue[1][0], 'Spotify')

                        launched = []

                        class FakeWorker:
                            def __init__(self, row, cfg, parent=None):
                                self.progress_sig = type('Sig', (), {'connect': lambda *a: None})()
                                self.log_sig = type('Sig', (), {'connect': lambda *a: None})()
                                self.finished_sig = type('Sig', (), {'connect': lambda *a: None})()
                                self.finished = type('Sig', (), {'connect': lambda *a: None})()
                                self.cfg = cfg

                            def start(self):
                                launched.append(self.cfg)

                            def abort_process_tree(self):
                                pass

                            def wait(self, ms=0):
                                pass

                        with patch.object(mlm_app, 'NativeDownloadWorker', FakeWorker):
                            win._start_next()

                        self.assertEqual(len(launched), 2)
                        self.assertEqual(launched[0]['svc'], 'TIDAL')
                        self.assertEqual(launched[1]['svc'], 'Spotify')
                        self.assertTrue(launched[1]['program'].lower().endswith(('spotdl.exe', 'spotdl')))
                        self.assertEqual(launched[1]['args'][launched[1]['args'].index('--format') + 1], 'm4a')
                        self.assertEqual(launched[1]['args'][launched[1]['args'].index('--bitrate') + 1], 'disable')
                        self.assertEqual(launched[1]['env']['PYTHONIOENCODING'], 'utf-8')

                        win.toggle_pause_queue()
                        self.assertTrue(win.pause_event.is_set())
                        win.cancel()
                        self.assertFalse(win.pause_event.is_set())
                        self.assertTrue(all(j['cancel'].is_set() for j in win.active_jobs.values()))
                finally:
                    if win is not None:
                        win.shutting_down = True
                        win.close()
                    QSettings.setDefaultFormat(old_fmt)

    def test_tiddl_flac_stream_download_and_metadata_audit(self):
        import base64
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from tiddl.download import downloadTrackStream
        from tiddl.models.api import TrackStream

        with tempfile.TemporaryDirectory() as tmp:
            src_flac = Path(tmp) / 'stream_src.flac'
            sf.write(str(src_flac), np.zeros((44100, 2)), 44100, subtype='PCM_24', format='FLAC')
            flac_bytes = src_flac.read_bytes()

            class StreamHandler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    return

                def do_GET(self):
                    self.send_response(200)
                    self.send_header('Content-Type', 'audio/flac')
                    self.send_header('Content-Length', str(len(flac_bytes)))
                    self.end_headers()
                    self.wfile.write(flac_bytes)

            srv = ThreadingHTTPServer(('127.0.0.1', 0), StreamHandler)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                manifest = base64.b64encode(json.dumps({
                    'mimeType': 'audio/flac',
                    'codecs': 'flac',
                    'encryptionType': 'NONE',
                    'urls': [f'http://127.0.0.1:{srv.server_port}/track.flac'],
                }).encode('utf-8')).decode('ascii')
                stream = TrackStream(
                    trackId=103805726,
                    assetPresentation='FULL',
                    audioMode='STEREO',
                    audioQuality='LOSSLESS',
                    manifestMimeType='application/vnd.tidal.bts',
                    manifestHash='abc',
                    manifest=manifest,
                    albumReplayGain=0.0,
                    albumPeakAmplitude=1.0,
                    trackReplayGain=0.0,
                    trackPeakAmplitude=1.0,
                    bitDepth=24,
                    sampleRate=44100,
                )
                data, ext = downloadTrackStream(stream)
                self.assertEqual(ext, '.flac')
                out_file = Path(tmp) / f'downloaded{ext}'
                out_file.write_bytes(data)

                tags = FLAC(out_file)
                tags['title'] = ['TIDAL Test Track']
                tags['artist'] = ['TIDAL Test Artist']
                tags['album'] = ['TIDAL Test Album']
                tags['isrc'] = ['USRC12345678']
                tags.save()

                title, fmt, qual, _ = mlm_app.flac_audit(out_file)
                self.assertEqual((title, fmt), ('TIDAL Test Track', 'FLAC'))
                self.assertIn('24 bits', qual)
                info = flac_information(out_file)
                self.assertIsNotNone(info)
                self.assertEqual(info['bits'], 24)
                self.assertEqual(info['isrc'], 'USRC12345678')
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=2)

    def test_flat_batch_folder_and_cover_embedding(self):
        from datetime import datetime
        from io import BytesIO
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dt = datetime(2026, 11, 28, 21, 46, 27)
            batch1 = mlm_app.make_download_batch_dir(root, dt)
            self.assertEqual(batch1.name, 'DOWNLOAD FEITO 28-11-2026 21-46-27')
            (batch1 / 'marker.txt').write_text('x', encoding='utf-8')
            batch2 = mlm_app.make_download_batch_dir(root, dt)
            self.assertEqual(batch2.name, 'DOWNLOAD FEITO 28-11-2026 21-46-27 (2)')

            staging = batch2 / '.staging_TIDAL_0'
            sub_a = staging / 'Artist A' / 'Album 1'
            sub_b = staging / 'Artist B' / 'Album 2'
            sub_a.mkdir(parents=True)
            sub_b.mkdir(parents=True)

            # Create tiny valid JPEG cover bytes
            buf = BytesIO()
            try:
                from PIL import Image
                Image.new('RGB', (16, 16), (30, 215, 96)).save(buf, format='JPEG')
                jpg_bytes = buf.getvalue()
            except Exception:
                jpg_bytes = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9'

            (sub_a / 'cover.jpg').write_bytes(jpg_bytes)
            flac_a = sub_a / 'Artist - Track.flac'
            flac_b = sub_b / 'Artist - Track.flac'
            sf.write(str(flac_a), np.zeros((22050, 2)), 44100, subtype='PCM_16', format='FLAC')
            sf.write(str(flac_b), np.zeros((22050, 2)), 44100, subtype='PCM_16', format='FLAC')
            (sub_a / 'playlist.m3u8').write_text('#EXTM3U\n', encoding='utf-8')

            moved, cov_count = mlm_app.flatten_audio_batch(staging, batch2)
            self.assertEqual(len(moved), 2)
            self.assertEqual(cov_count, 1)
            self.assertFalse(staging.exists())
            names = sorted(p.name for p in batch2.iterdir())
            self.assertEqual(names, ['Artist - Track (2).flac', 'Artist - Track.flac'])
            title_a, fmt_a, _, has_cov_a = mlm_app.flac_audit(batch2 / 'Artist - Track.flac')
            self.assertEqual((fmt_a, has_cov_a), ('FLAC', 'Sim'))

            # Check flat CLI templates and thumbnail conversion
            spot_flat = mlm_app.build_spotdl_download_args('https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M', flat_mode=True)
            self.assertEqual(spot_flat[spot_flat.index('--output') + 1], '{artists} - {title}.{output-ext}')
            yt_flat = mlm_app.build_ytdlp_download_args('https://music.youtube.com/playlist?list=PL123', 'YouTube Music', flat_mode=True)
            self.assertIn('--convert-thumbnails', yt_flat)
            self.assertEqual(yt_flat[yt_flat.index('-o') + 1], '%(artist,uploader)s - %(title)s.%(ext)s')

    def test_jwt_claim_decode_and_download_history(self):
        import base64
        payload_b64 = base64.urlsafe_b64encode(json.dumps({'uid': 123456, 'cc': 'BR', 'exp': 1900000000}).encode()).decode().rstrip('=')
        jwt_tok = f'Bearer eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.{payload_b64}.sig.'
        parsed = mlm_app.parse_tidal_token_payload(jwt_tok)
        self.assertEqual(parsed['user_id'], '123456')
        self.assertEqual(parsed['country_code'], 'BR')
        self.assertEqual(parsed['expires'], 1900000000)
        self.assertFalse(parsed['token'].endswith('.'))

        with tempfile.TemporaryDirectory() as tmp:
            hist_path = Path(tmp) / 'history.json'
            mlm_app.append_download_history({'source': 'TIDAL', 'tracks': 3, 'status': 'Concluído'}, hist_path)
            loaded = mlm_app.load_download_history(hist_path)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]['source'], 'TIDAL')
            mlm_app.clear_download_history(hist_path)
            self.assertEqual(mlm_app.load_download_history(hist_path), [])

    def test_audio_engine_spectral_lrc_progress_cache_and_isrc(self):
        import audio_engine

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sr = 44100
            t = np.linspace(0, 1.5, int(sr * 1.5), endpoint=False)
            # Genuine wide-spectrum signal (5 kHz + 20.5 kHz) vs low-pass upscaled signal (5 kHz only)
            sig_full = 0.25 * np.sin(2 * np.pi * 5000 * t) + 0.15 * np.sin(2 * np.pi * 20500 * t)
            sig_cut = 0.25 * np.sin(2 * np.pi * 5000 * t)
            f_full = root / 'full.flac'
            f_cut = root / 'upscale.flac'
            sf.write(str(f_full), sig_full, sr, subtype='PCM_16', format='FLAC')
            sf.write(str(f_cut), sig_cut, sr, subtype='PCM_16', format='FLAC')

            res_full = audio_engine.spectral_lossless_check(f_full)
            res_cut = audio_engine.spectral_lossless_check(f_cut)
            self.assertIn('Lossless Genuíno', res_full['verdict'])
            self.assertIn('Upscale', res_cut['verdict'])

            tags = FLAC(f_full)
            tags['LYRICS'] = ['[00:01.00] Linha de teste']
            tags.save()
            lrc = audio_engine.extract_lyrics_to_lrc(f_full)
            self.assertIsNotNone(lrc)
            self.assertIn('Linha de teste', lrc.read_text(encoding='utf-8'))

            # Progress parsing
            p1 = audio_engine.parse_progress_line('[download] Downloading item 12 of 50')
            self.assertEqual((p1['item_cur'], p1['item_tot']), (12, 50))
            p2 = audio_engine.parse_progress_line('[download]  48.5% of 10.00MiB at  4.20MiB/s ETA 00:01')
            self.assertEqual((p2['pct'], p2['speed']), (48, '4.20MiB/s'))
            p3 = audio_engine.parse_progress_line("INFO 'Lisztomania' • 88.55 Mbps • 26.49 MB")
            self.assertEqual((p3['track'], p3['speed']), ('Lisztomania', '88.55 Mbps'))

            # Cache & mobile copy
            cache = audio_engine.DownloadCache(root / 'cache.json')
            cache.put('TIDAL:https://tidal.com/track/1', f_full)
            self.assertEqual(cache.has_valid('TIDAL:https://tidal.com/track/1'), f_full)

            with tempfile.TemporaryDirectory() as tmp2:
                dev = Path(tmp2)
                copied, skipped = audio_engine.copy_folder_to_device(root, dev)
                self.assertEqual((copied, skipped), (2, 0))
                copied2, skipped2 = audio_engine.copy_folder_to_device(root, dev)
                self.assertEqual((copied2, skipped2), (0, 2))

            # Rename preset numbered
            spot_num = mlm_app.build_spotdl_download_args('https://open.spotify.com/playlist/123', rename_preset='flat_numbered')
            self.assertEqual(spot_num[spot_num.index('--output') + 1], '{list-position} - {artists} - {title}.{output-ext}')

            # Mocked Spotify -> TIDAL ISRC matching
            with patch.object(audio_engine, 'search_tidal_v2_tracks', return_value=[
                {'id': 987654, 'title': 'Track X', 'artist': {'name': 'Artist Y'}, 'duration': 200, 'isrc': 'US12345', 'audioQuality': 'HI_RES_LOSSLESS'}
            ]):
                upgraded, cnt = audio_engine.match_tracks_to_tidal_flac(
                    [{'title': 'Track X', 'artist': 'Artist Y', 'duration_s': 200, 'isrc': 'US12345', 'url': 'https://open.spotify.com/track/abc'}],
                    'tok', 'BR'
                )
                self.assertEqual(cnt, 1)
                self.assertEqual(upgraded[0]['url'], 'https://tidal.com/track/987654')

    def test_tidal_catalog_flac_upgrade_from_non_flac_playlist_track(self):
        import tidal_engine
        from types import SimpleNamespace

        non_flac = SimpleNamespace(id=101, title='Last Nite', artist=SimpleNamespace(name='The Strokes'), duration=193, isrc='USRC101', audioQuality='HIGH')
        flac_alt = SimpleNamespace(id=202, title='Last Nite', artist=SimpleNamespace(name='The Strokes'), duration=193, isrc='USRC101', audioQuality='HI_RES_LOSSLESS')

        class FakeApi:
            def getTrackStream(self, tid, quality='HI_RES_LOSSLESS'):
                if tid == 101:
                    return SimpleNamespace(audioQuality='HIGH')
                return SimpleNamespace(audioQuality='HI_RES_LOSSLESS')

            def getSearch(self, q):
                return SimpleNamespace(tracks=SimpleNamespace(items=[non_flac, flac_alt]))

        stream, chosen = tidal_engine._fetch_best_tidal_stream(FakeApi(), non_flac, 'HI_RES_LOSSLESS')
        self.assertEqual(chosen.id, 202)
        self.assertEqual(stream.audioQuality, 'HI_RES_LOSSLESS')

    def test_spotify_embed_preview_zero_cmd(self):
        import audio_engine
        sample_html = (
            '<html><script id="__NEXT_DATA__" type="application/json">'
            + json.dumps({
                'props': {'pageProps': {'state': {'data': {'entity': {
                    'name': 'Minha Playlist Teste',
                    'trackList': [
                        {'uri': 'spotify:track:4uLU6hMCjMI75M1A2tKUQC', 'title': 'Never Gonna Give You Up', 'subtitle': 'Rick Astley', 'duration': 213000}
                    ],
                }}}}}
            })
            + '</script></html>'
        ).encode('utf-8')

        class FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return sample_html

        with patch.object(audio_engine, 'urlopen', return_value=FakeResp()):
            prev = audio_engine.fetch_playlist_preview('https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M')
        self.assertEqual(prev['source'], 'Spotify')
        self.assertEqual(prev['title'], 'Minha Playlist Teste')
        self.assertEqual(len(prev['tracks']), 1)
        self.assertEqual(prev['tracks'][0]['title'], 'Never Gonna Give You Up')
        self.assertEqual(prev['tracks'][0]['artist'], 'Rick Astley')

    def test_preview_dialog_four_columns_select_all_and_tidal_flac_option(self):
        from PySide6.QtCore import Qt
        self.assertIn('tidal_flac', mlm_app.SPOTIFY_QUALITIES)
        win = mlm_app.MainWindow()
        try:
            idx = win.spotify_quality.findData('tidal_flac')
            self.assertGreaterEqual(idx, 0)
            win.spotify_quality.setCurrentIndex(idx)
            self.assertEqual(win.spotify_quality.currentData(), 'tidal_flac')

            with patch.object(mlm_app.PlaylistPreviewDialog, '_load_preview', return_value=None):
                dlg = mlm_app.PlaylistPreviewDialog(win, 'https://open.spotify.com/playlist/123')
            try:
                self.assertEqual(dlg.table.columnCount(), 4)
                headers = [dlg.table.horizontalHeaderItem(i).text() for i in range(4)]
                self.assertEqual(headers, ['✓', 'Faixa', 'Artista', 'Qualidade / Fonte'])
                self.assertEqual(dlg.table.horizontalScrollBarPolicy(), Qt.ScrollBarAsNeeded)
                dlg.tracks = [
                    {'title': 'Song 1', 'artist': 'Artist 1', 'url': 'https://open.spotify.com/track/1', 'quality': 'Spotify HQ'},
                    {'title': 'Song 2', 'artist': 'Artist 2', 'url': 'https://open.spotify.com/track/2', 'quality': 'Spotify HQ'},
                ]
                dlg._populate()
                checked_cnt = lambda: sum(
                    1 for r in range(dlg.table.rowCount())
                    if dlg.table.item(r, 0).checkState() == Qt.Checked
                )
                self.assertEqual(checked_cnt(), 2)
                dlg.select_all_chk.setChecked(False)
                self.assertEqual(checked_cnt(), 0)
                dlg.select_all_chk.setChecked(True)
                self.assertEqual(checked_cnt(), 2)
            finally:
                dlg.close()
        finally:
            win.close()

    def test_spotify_pathfinder_gt100_dual_token_flac_and_variant_guard(self):
        import base64
        import audio_engine, tidal_engine
        from types import SimpleNamespace

        # 1) Pathfinder paginates >100 Spotify tracks cleanly across 2 pages
        emb_html = '<html><script>var x={"accessToken":"tok_abc"};</script></html>'.encode('utf-8')
        page1 = {
            'data': {'playlistV2': {
                'name': 'Playlist Grande',
                'content': {
                    'totalCount': 102,
                    'items': [
                        {'itemV2': {'data': {
                            '__typename': 'Track',
                            'uri': f'spotify:track:tr{i}',
                            'name': f'Track {i}',
                            'artists': {'items': [{'profile': {'name': 'Artist A'}}]},
                            'albumOfTrack': {'name': 'Album X'},
                            'trackDuration': {'totalMilliseconds': 200000},
                        }}}
                        for i in range(1, 101)
                    ],
                },
            }}
        }
        page2 = {
            'data': {'playlistV2': {
                'name': 'Playlist Grande',
                'content': {
                    'totalCount': 102,
                    'items': [
                        {'itemV2': {'data': {
                            '__typename': 'Track',
                            'uri': f'spotify:track:tr{i}',
                            'name': f'Track {i}',
                            'artists': {'items': [{'profile': {'name': 'Artist A'}}]},
                            'albumOfTrack': {'name': 'Album X'},
                            'trackDuration': {'totalMilliseconds': 200000},
                        }}}
                        for i in (101, 102)
                    ],
                },
            }}
        }
        call_n = {'n': 0}

        class FakeResp:
            def __init__(self, data): self._d = data
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return self._d

        def fake_urlopen(req, timeout=12):
            u = req.full_url if hasattr(req, 'full_url') else str(req)
            if 'embed/playlist' in u:
                return FakeResp(emb_html)
            call_n['n'] += 1
            return FakeResp(json.dumps(page1 if call_n['n'] == 1 else page2).encode('utf-8'))

        with patch.object(audio_engine, 'urlopen', side_effect=fake_urlopen):
            prev = audio_engine.fetch_playlist_preview('https://open.spotify.com/playlist/6lUszg6R0pKgphRnQDKkUB')
        self.assertEqual(len(prev['tracks']), 102)
        self.assertEqual(prev['tracks'][-1]['album'], 'Album X')

        # 2) rank_tidal_candidates rejects Remix/Karaoke (in track OR album title) while ranking Hi-Res > 16-bit
        cands = [
            {'id': 1, 'title': 'Last Nite (Remix)', 'artist': {'name': 'The Strokes'}, 'duration': 193, 'audioQuality': 'HI_RES_LOSSLESS'},
            {'id': 4, 'title': 'Last Nite', 'album': {'title': 'Last Nite (OMRI. Remix)'}, 'artist': {'name': 'The Strokes'}, 'duration': 193, 'audioQuality': 'HI_RES_LOSSLESS'},
            {'id': 2, 'title': 'Last Nite', 'album': {'title': 'Is This It'}, 'artist': {'name': 'The Strokes'}, 'duration': 193, 'audioQuality': 'LOSSLESS'},
            {'id': 3, 'title': 'Last Nite - 2001 Remaster', 'album': {'title': 'Is This It'}, 'artist': {'name': 'The Strokes'}, 'duration': 193, 'audioQuality': 'HI_RES_LOSSLESS'},
        ]
        ranked = audio_engine.rank_tidal_candidates(cands, 'Last Nite', 'The Strokes', duration_s=193)
        self.assertEqual([c['id'] for c in ranked], [3, 2])

        # 3) Dual-token fallback upgrades primary HIGH (cid 13319 behavior) via secondary 16-bit token
        tr = SimpleNamespace(id=1798871, title='Last Nite', artist=SimpleNamespace(name='The Strokes'), duration=193, isrc='', audioQuality='LOSSLESS')

        class PrimaryApi:
            def getTrackStream(self, tid, quality='HI_RES_LOSSLESS'):
                return SimpleNamespace(audioQuality='HIGH')
            def getSearch(self, q):
                return SimpleNamespace(tracks=SimpleNamespace(items=[]))

        class SecondaryApi:
            def getTrackStream(self, tid, quality='LOSSLESS'):
                return SimpleNamespace(audioQuality='LOSSLESS' if quality == 'LOSSLESS' else 'HIGH')

        stream, chosen = tidal_engine._fetch_best_tidal_stream(PrimaryApi(), tr, 'HI_RES_LOSSLESS', secondary_api=SecondaryApi())
        self.assertEqual(chosen.id, 1798871)
        self.assertEqual(stream.audioQuality, 'LOSSLESS')

        # 4) save_tidal_token preserves legacy cid=13319 as hires_token when connecting new 4N3n token
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / 'cfg'
            mus_dir = Path(tmp) / 'mus'
            p_old = base64.urlsafe_b64encode(json.dumps({'uid': 99, 'cc': 'BR', 'cid': 13319, 'exp': 1900000000}).encode()).decode().rstrip('=')
            p_new = base64.urlsafe_b64encode(json.dumps({'uid': 99, 'cc': 'BR', 'cid': 22222, 'exp': 1900000000}).encode()).decode().rstrip('=')
            t_old = f'eyJ0eXAiOiJKV1QifQ.{p_old}.sig'
            t_new = f'eyJ0eXAiOiJKV1QifQ.{p_new}.sig'
            mlm_app.save_tidal_token(cfg_dir, mus_dir, t_old, 'ref_old')
            self.assertTrue(mlm_app.read_tidal_token_info(cfg_dir)['lossless_16_blocked'])
            mlm_app.save_tidal_token(cfg_dir, mus_dir, t_new, 'ref_new')
            info2 = mlm_app.read_tidal_token_info(cfg_dir)
            self.assertFalse(info2['lossless_16_blocked'])
            self.assertEqual(info2['hires_token'], t_old)
            self.assertEqual(info2['token'], t_new)

        # 5) 16-bit LOSSLESS playlist track upgrades to 24-bit HI_RES_LOSSLESS when catalog has Hi-Res release
        lo_tr = SimpleNamespace(id=301, title='Track Z', artist=SimpleNamespace(name='Artist Z'), duration=200, isrc='USZ301', audioQuality='LOSSLESS')
        hr_tr = SimpleNamespace(
            id=302, title='Track Z', artist=SimpleNamespace(name='Artist Z'), duration=200, isrc='USZ301',
            audioQuality='HI_RES_LOSSLESS', mediaMetadata=SimpleNamespace(tags=['HIRES_LOSSLESS']),
        )

        class HiResUpgradeApi:
            def getTrackStream(self, tid, quality='HI_RES_LOSSLESS'):
                return SimpleNamespace(audioQuality='HI_RES_LOSSLESS' if tid == 302 else 'LOSSLESS')
            def getSearch(self, q):
                return SimpleNamespace(tracks=SimpleNamespace(items=[lo_tr, hr_tr]))

        st24, ch24 = tidal_engine._fetch_best_tidal_stream(HiResUpgradeApi(), lo_tr, 'HI_RES_LOSSLESS')
        self.assertEqual(ch24.id, 302)
        self.assertEqual(st24.audioQuality, 'HI_RES_LOSSLESS')

        # 6) _make_tidal_api uses SharedTLSAdapter (zero SQLite CachedSession) and sets from_cache=False
        api_obj = tidal_engine._make_tidal_api('tok', '1', 'BR')
        try:
            self.assertIsInstance(api_obj.session, tidal_engine._NoCacheSession)
            self.assertIsInstance(api_obj.session.get_adapter('https://api.tidal.com'), audio_engine.SharedTLSAdapter)
        finally:
            api_obj.session.close()

    def test_perf_log_and_queue_based_worker_delivery(self):
        import queue
        import audio_engine
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {'APPDATA': tmp}):
                audio_engine.log_perf('TEST_EVENT', tracks=4, ms=125)
                perf_file = audio_engine.get_perf_log_path()
                self.assertTrue(perf_file.is_file())
                content = perf_file.read_text(encoding='utf-8')
                self.assertIn('TEST_EVENT', content)
                self.assertIn('tracks=4', content)
                self.assertIn('ms=125', content)

                os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
                from PySide6.QtCore import QSettings
                from PySide6.QtWidgets import QApplication
                _ = QApplication.instance() or QApplication([])
                old_fmt = QSettings.defaultFormat()
                QSettings.setDefaultFormat(QSettings.IniFormat)
                QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, tmp)
                win = None
                try:
                    win = mlm_app.MainWindow()
                    win.path_box.setText(tmp)
                    win.download_policy.setCurrentIndex(win.download_policy.findData('auto'))
                    win.quality.setCurrentIndex(win.quality.findData('max'))
                    win.links.setPlainText('https://tidal.com/track/103805726')

                    launched_cfg = []

                    class CaptureWorker:
                        def __init__(self, row, cfg, parent=None):
                            self.progress_sig = type('Sig', (), {'connect': lambda *a: None})()
                            self.log_sig = type('Sig', (), {'connect': lambda *a: None})()
                            self.finished_sig = type('Sig', (), {'connect': lambda *a: None})()
                            self.finished = type('Sig', (), {'connect': lambda *a: None})()
                            launched_cfg.append((row, cfg))

                        def start(self):
                            pass

                        def abort_process_tree(self):
                            pass

                        def wait(self, ms=0):
                            pass

                    with patch.object(mlm_app, 'NativeDownloadWorker', CaptureWorker):
                        win.add_jobs()

                    self.assertEqual(len(launched_cfg), 1)
                    row, cfg = launched_cfg[0]
                    self.assertIn('log_queue', cfg)
                    self.assertIn('progress_queue', cfg)
                    self.assertIn('done_queue', cfg)
                    cfg['tidal_token'] = 'fake_tok'
                    cfg['tidal_uid'] = '123'
                    cfg['tidal_cc'] = 'BR'

                    out_flac = Path(cfg['target_dir']) / 'ok.flac'
                    out_flac.parent.mkdir(parents=True, exist_ok=True)
                    sf.write(str(out_flac), np.zeros((4410, 2)), 44100, subtype='PCM_16', format='FLAC')

                    def fake_tidal_dl(**kwargs):
                        cb = kwargs.get('on_progress')
                        if cb:
                            cb({'pct': 50, 'status': 'Baixando 1/2', 'done': 1, 'total': 2})
                        return {'title': 'Song', 'total': 2, 'files': [out_flac], 'failed': [], 'cancelled': False}

                    worker = mlm_app.NativeDownloadWorker(row, cfg)
                    prog_emits = []
                    done_emits = []
                    worker.progress_sig.connect(lambda *a: prog_emits.append(a))
                    worker.finished_sig.connect(lambda *a: done_emits.append(a))
                    with patch.object(mlm_app, 'download_tidal_resource_native', side_effect=fake_tidal_dl):
                        worker.run()

                    self.assertEqual(prog_emits, [])
                    self.assertEqual(done_emits, [])
                    self.assertFalse(cfg['progress_queue'].empty())
                    self.assertFalse(cfg['done_queue'].empty())
                    win._drain_log_queue()
                    self.assertEqual(len(win.active_jobs), 0)
                    perf_after = perf_file.read_text(encoding='utf-8')
                    self.assertIn('JOB_START', perf_after)
                    self.assertIn('JOB_DONE', perf_after)
                finally:
                    if win is not None:
                        win.shutting_down = True
                        win.close()
                    QSettings.setDefaultFormat(old_fmt)

    def test_v2_candidate_matching_versions_and_per_thread_sessions(self):
        import threading
        import audio_engine
        import tidal_engine

        cands = [
            {
                'id': 10, 'title': 'All The Stars', 'version': '',
                'artists': [{'name': 'Kendrick Lamar'}, {'name': 'SZA'}],
                'album': {'title': 'Black Panther The Album'},
                'duration': 232, 'audioQuality': 'LOSSLESS', 'mediaMetadata': {'tags': ['LOSSLESS']},
            },
            {
                'id': 11, 'title': 'All The Stars', 'version': '',
                'artists': [{'name': 'Kendrick Lamar'}],
                'album': {'title': 'Black Panther The Album'},
                'duration': 232, 'audioQuality': 'HI_RES_LOSSLESS', 'mediaMetadata': {'tags': ['HIRES_LOSSLESS']},
            },
        ]
        ranked = audio_engine.rank_tidal_candidates(
            cands,
            'All The Stars (with SZA) - From "Black Panther: The Album"',
            'Kendrick Lamar, SZA',
            duration_s=232,
        )
        self.assertEqual([c['id'] for c in ranked], [11, 10])

        api = tidal_engine._make_tidal_api('tok', '1', 'BR')
        seen_ids = []
        try:
            def grab_id():
                seen_ids.append(id(api.session._get_worker_session()))
            threads = [threading.Thread(target=grab_id) for _ in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
            self.assertEqual(len(set(seen_ids)), 3)
        finally:
            api.session.close()

    def test_cover_art_watch_mp3_poweramp_m3u8_and_curation(self):
        import audio_engine
        from mutagen.flac import Picture

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            flac_p = root / 'Artist - Track.flac'
            sf.write(str(flac_p), np.zeros((22050, 2)), 44100, subtype='PCM_16', format='FLAC')
            fl = FLAC(flac_p)
            pic = Picture()
            pic.type = 3
            pic.mime = 'image/jpeg'
            pic.data = b'\xff\xd8\xff\xe0FAKEJPEG'
            fl.add_picture(pic)
            fl.save()

            cov = audio_engine.extract_embedded_cover_bytes(flac_p)
            self.assertEqual(cov, b'\xff\xd8\xff\xe0FAKEJPEG')

            m3u = audio_engine.write_poweramp_m3u8([flac_p], 'Tudao', root)
            self.assertTrue(m3u.is_file())
            txt = m3u.read_text(encoding='utf-8')
            self.assertIn('#EXTM3U', txt)
            self.assertIn('Artist - Track.flac', txt)

            ffmpeg_bin = mlm_app.executable('ffmpeg')
            if ffmpeg_bin:
                mp3_dir = root / 'watch_mp3'
                mp3s = audio_engine.export_compact_copy([flac_p], mp3_dir, codec='mp3', bitrate='256k', ffmpeg_bin=ffmpeg_bin)
                self.assertEqual(len(mp3s), 1)
                self.assertEqual(mp3s[0].suffix.lower(), '.mp3')

            self.assertIn('mp3_watch', mlm_app.SPOTIFY_QUALITIES)

            # Mocked TIDAL curation radio returns non-duplicate tracks
            class FakeResp:
                def __init__(self, status_code, payload):
                    self.status_code = status_code
                    self._p = payload
                def json(self):
                    return self._p

            class FakeSess:
                def get(self, url, headers=None, timeout=8):
                    return FakeResp(200, {'items': [
                        {'id': 111, 'title': 'Existing', 'artist': {'name': 'Seed'}, 'duration': 200, 'audioQuality': 'LOSSLESS'},
                        {'id': 222, 'title': 'Recommended Song', 'artist': {'name': 'Similar Artist'}, 'album': {'title': 'Alb', 'cover': 'a-b-c'}, 'duration': 210, 'audioQuality': 'HI_RES_LOSSLESS'},
                    ]})

            with patch.object(audio_engine, '_get_pooled_session', return_value=FakeSess()):
                sugg = audio_engine.fetch_similar_tracks_for_seeds(
                    [{'title': 'Existing', 'artist': 'Seed', 'url': 'https://tidal.com/track/111'}],
                    'tok', 'BR', limit=10,
                )
            self.assertEqual(len(sugg), 1)
            self.assertEqual(sugg[0]['id'], '222')
            self.assertEqual(sugg[0]['quality'], 'HI_RES_LOSSLESS')

    def test_zero_duplicate_extra_exclude_curated_genres_and_cancel_unlock(self):
        import threading
        import audio_engine

        # 1. Extra exclude catches alternate releases/remasters already in playlist or disk
        class FakeSess:
            def get(self, url, headers=None, timeout=8):
                return type('R', (), {
                    'status_code': 200,
                    'json': lambda _s: {'items': [
                        {'id': 901, 'title': 'Fences (Remastered)', 'artist': {'name': 'Phoenix'}, 'duration': 220, 'audioQuality': 'LOSSLESS'},
                        {'id': 902, 'title': 'Lasso', 'artist': {'name': 'Phoenix'}, 'duration': 170, 'audioQuality': 'LOSSLESS'},
                        {'id': 903, 'title': 'Midnight Pretenders', 'artist': {'name': 'Tomoko Aran'}, 'album': {'title': 'Fuyukukan', 'cover': '1-2-3'}, 'duration': 340, 'audioQuality': 'HI_RES_LOSSLESS'},
                    ]}
                })()

        with patch.object(audio_engine, '_get_pooled_session', return_value=FakeSess()):
            sugg = audio_engine.fetch_similar_tracks_for_seeds(
                [{'title': 'Lisztomania', 'artist': 'Phoenix', 'url': 'https://tidal.com/track/100'}],
                'tok', 'BR', limit=10,
                extra_exclude_tracks=[
                    {'title': 'Fences', 'artist': 'Phoenix', 'id': '555'},
                    {'title': 'Lasso - Radio Edit', 'artist': 'Phoenix', 'id': '556'},
                ],
            )
        self.assertEqual([t['id'] for t in sugg], ['903'])

        # 2. Curated genre feed excludes owned tracks (fully hermetic offline test)
        fake_feed = {
            'title': 'Eletrônica',
            'playlists': [],
            'mixes': [],
            'tracks': [
                {'id': '902', 'title': 'Lasso', 'artist': 'Phoenix', 'album': 'Wolfgang', 'quality': 'LOSSLESS', 'url': 'https://tidal.com/track/902'},
                {'id': '999', 'title': 'Genesis', 'artist': 'Justice', 'album': 'Cross', 'quality': 'LOSSLESS', 'url': 'https://tidal.com/track/999'},
            ],
            'albums': [],
        }
        with patch.object(audio_engine, 'fetch_tidal_page_feed', return_value=fake_feed), \
             patch.object(audio_engine, '_get_pooled_session', side_effect=OSError('offline')):
            curated = audio_engine.fetch_curated_discovery_playlist(
                'eletronica', 'tok', 'BR',
                exclude_tracks=[{'title': 'Lasso', 'artist': 'Phoenix'}],
                limit=10,
            )
        self.assertEqual([t['id'] for t in curated['tracks']], ['999'])
        self.assertEqual(curated['filtered_out'], 1)

        # 3. Cancelled match_tracks_to_tidal_flac exits early without HTTP calls
        ev_cancel = threading.Event()
        ev_cancel.set()
        with patch.object(audio_engine, 'search_tidal_v2_tracks', side_effect=AssertionError('Should not search when cancelled')):
            out, cnt = audio_engine.match_tracks_to_tidal_flac(
                [{'title': 'A', 'artist': 'B', 'url': 'https://open.spotify.com/track/1'}],
                'tok', 'BR', cancel_event=ev_cancel,
            )
        self.assertEqual(cnt, 0)
        self.assertEqual(len(out), 1)

    def test_poweramp_waveform_and_cancel_frees_slot_immediately(self):
        import threading
        from PySide6.QtWidgets import QApplication, QTableWidgetItem
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(mlm_app.MainWindow, '_refresh_deps', lambda self: None), \
                 patch.object(mlm_app.MainWindow, 'refresh_history', lambda self: None):
                win = mlm_app.MainWindow()
                try:
                    win.path_box.setText(tmp)
                    self.assertTrue(hasattr(win, 'now_playing_page'))
                    self.assertTrue(hasattr(win, 'np_waveform'))
                    self.assertTrue(hasattr(win, 'lib_waveform'))
                    self.assertTrue(hasattr(win, 'explore_hero'))
                    win.np_waveform.set_progress(30000, 120000)

                    # Simulate active job + queued job and verify cancel frees slot immediately
                    ev = threading.Event()
                    win.table.setRowCount(2)
                    for r, st in ((0, 'Baixando...'), (1, 'Na fila')):
                        win.table.setItem(r, 0, QTableWidgetItem('TIDAL'))
                        win.table.setItem(r, 1, QTableWidgetItem(f'Track {r}'))
                        win.table.setItem(r, 2, QTableWidgetItem('FLAC'))
                        win.table.setItem(r, 3, QTableWidgetItem(st))
                    win.active_jobs[0] = {'worker': None, 'cancel': ev, 'svc': 'TIDAL', 'url': 'u0', 'disp': 'Tudao'}
                    win.queue.append(('Spotify', 'u1', 1, tmp, True, 'FLAC', 'flat_artist', 0, 'Top indies'))

                    win.cancel()
                    self.assertTrue(ev.is_set())
                    self.assertEqual(len(win.active_jobs), 0)
                    self.assertIn(0, win._cancelling_jobs)
                    self.assertEqual(len(win.queue), 0)
                    self.assertEqual(win.table.item(0, 3).text(), 'Cancelando...')
                    self.assertEqual(win.table.item(1, 3).text(), 'Cancelado')

                    # Late worker completion clears _cancelling_jobs and sets Cancelado
                    win._on_worker_finished(0, {
                        'exit_code': 130, 'cancelled': True, 'title': 'Tudao',
                        'files': [], 'failed': [], 'audits': [],
                        'target_dir': Path(tmp), 'svc': 'TIDAL', 'url': 'u0',
                    })
                    self.assertEqual(win.table.item(0, 3).text(), 'Cancelado')
                    self.assertNotIn(0, win._cancelling_jobs)
                finally:
                    win.close()

    def test_fullscreen_now_playing_and_synced_lrc_lyrics(self):
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        lrc = (
            '[ti:Carry On]\n'
            '[00:18.17] Well, I woke up\n'
            '[00:27.46] Every day is a battle I face\n'
            '[00:40.70] Strange life I live\n'
        )
        parsed = mlm_app.parse_lrc_lyrics(lrc)
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0], (18170, 'Well, I woke up'))
        self.assertEqual(parsed[1], (27460, 'Every day is a battle I face'))

        with patch.object(mlm_app.MainWindow, '_refresh_deps', lambda self: None), \
             patch.object(mlm_app.MainWindow, 'refresh_history', lambda self: None):
            win = mlm_app.MainWindow()
            try:
                win.np_lyrics_view.set_lyrics(lrc)
                win.np_lyrics_view.update_position(28000)
                lv = win.np_lyrics_view
                # A introdução instrumental (>= 5 s) vira uma linha '♪' antes do primeiro verso (lógica do YumaPlayer)
                self.assertEqual(lv._labels[lv._active_idx].text(), 'Every day is a battle I face')
                self.assertIn('#D4AF37', lv._labels[lv._active_idx].styleSheet())
                lv.nudge_offset(-2000)  # atrasa a letra: volta ao verso anterior
                self.assertEqual(lv._labels[lv._active_idx].text(), 'Well, I woke up')
                lv.set_user_offset(0)

                # Fullscreen Now Playing hides topbar & sidebar; leaving restores them
                win._switch(mlm_app.TAB_NOW_PLAYING, record=True)
                app.processEvents()
                self.assertTrue(win._topbar_frame.isHidden())
                self.assertTrue(win._sidebar_frame.isHidden())
                self.assertEqual(win.np_cover_lbl.minimumWidth(), 460)
                self.assertEqual(win.np_cover_lbl.maximumWidth(), 460)

                win._switch(mlm_app.TAB_EXPLORE, record=True)
                self.assertFalse(win._topbar_frame.isHidden())
                self.assertFalse(win._sidebar_frame.isHidden())
            finally:
                win.close()

    def test_404_track_hint_recovery_and_parallel_dash_assembly(self):
        from types import SimpleNamespace
        import audio_engine
        import tidal_engine

        class FakeTrackObj:
            def __init__(self, tid, title, artist):
                self.id = tid
                self.title = title
                self.artist = SimpleNamespace(name=artist)
                self.artists = [self.artist]
                self.album = SimpleNamespace(title='Test Album', cover='')
                self.trackNumber = 1
                self.duration = 200
                self.isrc = ''
                self.audioQuality = 'HI_RES_LOSSLESS'
                self.mediaMetadata = SimpleNamespace(tags=['HIRES_LOSSLESS'])

        class FakeApi:
            country_code = 'BR'
            _auth_token = 'tok'

            def __init__(self):
                self.session = SimpleNamespace(close=lambda: None)

            def getTrack(self, tid):
                if int(tid) == 22372119:
                    raise RuntimeError('Track [22372119] not found (404 - 2001)')
                return FakeTrackObj(tid, 'Last Nite', 'The Strokes')

            def getTrackStream(self, tid, quality='HI_RES_LOSSLESS'):
                return SimpleNamespace(audioQuality='LOSSLESS')

            def getLyrics(self, tid):
                return SimpleNamespace(subtitles='')

        class FakeCdnResp:
            def __init__(self, data):
                self.status_code = 200
                self._data = data
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def raise_for_status(self):
                pass
            def iter_content(self, chunk_size=65536):
                yield self._data

        # Segment 0 carries a valid FLAC signature and enough bytes to pass the
        # integrity check; the others stay short so the assembly order is easy to assert.
        seg_data = {
            0: b'fLaC' + b'\x00' * 2048,
            1: b'SEG1-',
            2: b'SEG2-',
            3: b'SEG3-',
        }

        class FakeCdnSess:
            def get(self, url, timeout=25, stream=True):
                idx = int(url.rsplit('/', 1)[-1])
                return FakeCdnResp(seg_data[idx])
            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            fake_api = FakeApi()
            with patch.object(tidal_engine, '_make_tidal_api', return_value=fake_api), \
                 patch.object(tidal_engine, 'search_tidal_v2_tracks', return_value=[{
                     'id': 99999, 'title': 'Last Nite', 'artist': {'name': 'The Strokes'},
                     'artists': [{'name': 'The Strokes'}], 'album': {'title': 'Is This It'},
                     'duration': 200, 'audioQuality': 'LOSSLESS',
                 }]), \
                 patch.object(tidal_engine, 'make_pooled_session', return_value=FakeCdnSess()), \
                 patch('tiddl.download.parseTrackStream', return_value=(
                     ['https://cdn/0', 'https://cdn/1', 'https://cdn/2', 'https://cdn/3'], '.flac'
                 )), \
                 patch.object(tidal_engine, 'unwrap_flac_no_window', lambda p, f: None), \
                 patch('tiddl.metadata.addMetadata', lambda *a, **kw: None):
                res = tidal_engine.download_tidal_resource_native(
                    url='https://tidal.com/track/22372119',
                    token='tok',
                    user_id='1',
                    country_code='BR',
                    out_dir=out_dir,
                    extra_urls=['https://tidal.com/track/22372119'],
                    track_hints={'22372119': {'id': '22372119', 'title': 'Last Nite', 'artist': 'The Strokes', 'duration_s': 200}},
                    job_row=3,
                )
            self.assertEqual(res['failed'], [])
            self.assertEqual(len(res['files']), 1)
            self.assertEqual(res['files'][0].read_bytes(),
                             seg_data[0] + seg_data[1] + seg_data[2] + seg_data[3])

    def test_credits_eq_presets_radio_and_space_hotkey(self):
        from PySide6.QtWidgets import QApplication
        import audio_engine
        app = QApplication.instance() or QApplication([])

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'Song.flac'
            sf.write(str(p), np.zeros((11025, 2)), 44100, subtype='PCM_16', format='FLAC')
            fl = FLAC(p)
            fl['title'] = ['Test Song']
            fl['artist'] = ['Test Artist']
            fl['composer'] = ['Someone Cool']
            fl.save()

            cred = audio_engine.extract_local_track_credits(p)
            self.assertEqual(cred['title'], 'Test Song')
            self.assertEqual(cred['artist'], 'Test Artist')
            self.assertIn(('Compositor', ['Someone Cool']), cred['credits'])

            flat_out = audio_engine.render_ffmpeg_eq_temp(p, 'flat', Path(tmp) / 'eq', mlm_app.executable('ffmpeg'))
            self.assertEqual(flat_out, p)

            # Mocked TIDAL online credits API
            class FakeResp:
                def __init__(self, st, pld):
                    self.status_code = st
                    self._p = pld
                def json(self):
                    return self._p

            class FakeSess:
                def get(self, url, headers=None, timeout=8):
                    if '/credits' in url:
                        return FakeResp(200, [{'type': 'Producer', 'contributors': [{'name': 'Nigel Godrich'}]}])
                    return FakeResp(200, {'title': 'Take Me To Church', 'artists': [{'name': 'Hozier'}], 'album': {'title': 'Hozier', 'releaseDate': '2014-09-19'}, 'isrc': 'IEACJ1300031', 'audioQuality': 'LOSSLESS'})

            with patch.object(audio_engine, '_get_pooled_session', return_value=FakeSess()):
                tcred = audio_engine.fetch_tidal_track_credits('1234', 'tok', 'BR')
            self.assertEqual(tcred['isrc'], 'IEACJ1300031')
            self.assertIn(('Producer', ['Nigel Godrich']), tcred['credits'])

            with patch.object(mlm_app.MainWindow, '_refresh_deps', lambda self: None), \
                 patch.object(mlm_app.MainWindow, 'refresh_history', lambda self: None):
                win = mlm_app.MainWindow()
                try:
                    self.assertTrue(hasattr(win, 'np_tab_credits'))
                    self.assertTrue(hasattr(win, 'np_eq_btn'))
                    self.assertTrue(hasattr(win, 'lib_eq_combo'))
                    self.assertTrue(hasattr(win, 'np_radio_card'))
                    win._populate_np_similar_items([
                        {'id': '777', 'title': 'Suggested Track', 'artist': 'Indie Band', 'url': 'https://tidal.com/track/777'}
                    ])
                    self.assertEqual(win.np_similar_list.count(), 1)
                    win._switch(mlm_app.TAB_NOW_PLAYING, record=False)
                    win._current_play_track = {'title': 'Test Song', 'artist': 'Test Artist', 'orig_path': str(p)}
                    win._open_np_drawer('credits')
                    self.assertFalse(win.np_credits_scroll.isHidden())
                    self.assertIn('Someone Cool', win.np_credits_lbl.text())
                finally:
                    win.close()

    def test_unified_sidebar_bottom_lyrics_auto_reload_and_nonblocking_eq_scan(self):
        import threading
        import time
        from PySide6.QtCore import QBuffer, QIODevice
        from PySide6.QtGui import QColor, QImage
        from PySide6.QtWidgets import QApplication
        import numpy as np
        import soundfile as sf
        from mutagen.flac import FLAC, Picture
        import audio_engine

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_dir = root / 'music'
            music_dir.mkdir(parents=True)
            sr = 44100
            pcm = np.zeros((sr, 2), dtype=np.float32)
            img = QImage(64, 64, QImage.Format_RGB32)
            img.fill(QColor('#00e5ff'))
            buf = QBuffer()
            buf.open(QIODevice.WriteOnly)
            img.save(buf, 'PNG')
            png_bytes = bytes(buf.data())

            tracks_meta = [('Track One', 'Alpha', 'Lyrics for first track'), ('Track Two', 'Beta', 'Lyrics for second track')]
            paths = []
            for idx, (ttl, art, lyr) in enumerate(tracks_meta):
                fp = music_dir / f'{idx+1:02d} - {art} - {ttl}.flac'
                sf.write(str(fp), pcm, sr, format='FLAC')
                fl = FLAC(fp)
                fl['title'] = [ttl]
                fl['artist'] = [art]
                pic = Picture()
                pic.type = 3
                pic.mime = 'image/png'
                pic.data = png_bytes
                fl.add_picture(pic)
                fl.save()
                fp.with_suffix('.lrc').write_text(f'[00:01.00] {lyr}\n', encoding='utf-8')
                # Ensure distinct mtime order so sort is deterministic
                os.utime(fp, (1700000000 + idx * 10, 1700000000 + idx * 10))
                paths.append(fp)

            eq_out = audio_engine.render_ffmpeg_eq_temp(paths[0], 'bass', root / 'eq_cache', mlm_app.executable('ffmpeg'))
            self.assertEqual(eq_out.suffix.lower(), '.wav')
            self.assertTrue(eq_out.is_file() and eq_out.stat().st_size > 1000)

            mlm_app.clear_executable_cache()
            self.assertIsNotNone(mlm_app.executable('ffmpeg'))

            with patch.object(mlm_app.MainWindow, '_refresh_deps', lambda self: None), \
                 patch.object(mlm_app.MainWindow, 'refresh_history', lambda self: None):
                win = mlm_app.MainWindow()
                try:
                    # Sidebar unified: Músicas present, redundant Player Agora removed
                    self.assertIn(mlm_app.TAB_LIBRARY, win.nav_indices)
                    self.assertNotIn(mlm_app.TAB_NOW_PLAYING, win.nav_indices)

                    win.path_box.setText(str(music_dir))
                    win.base = music_dir
                    win._switch(mlm_app.TAB_LIBRARY)
                    deadline = time.monotonic() + 5.0
                    while win._lib_scan_running and time.monotonic() < deadline:
                        app.processEvents()
                        time.sleep(0.01)
                    self.assertEqual(win.lib_table.rowCount(), 2)

                    # Cached visit skips re-scan immediately
                    prev_sig = win._lib_scan_sig
                    win.scan_library(force=False)
                    self.assertEqual(win._lib_scan_sig, prev_sig)
                    self.assertFalse(win._lib_scan_running)

                    # Double-click track 0 opens Fullscreen Player already showing Lyrics
                    win.lib_table.selectRow(0)
                    win._play_selected_track()
                    app.processEvents()
                    self.assertEqual(win.stack.currentIndex(), mlm_app.TAB_NOW_PLAYING)
                    self.assertEqual(win._np_active_mode, 'lyrics')
                    self.assertFalse(win.np_drawer.isHidden())
                    first_lbls = ' '.join(lb.text() for lb in win.np_lyrics_view._labels)
                    self.assertIn('second track', first_lbls)  # sorted newest first (Track Two)

                    # Simultaneous download progress must NOT overwrite playing track bottom_title
                    win.active_jobs[0] = {'svc': 'TIDAL', 'url': 'u', 'target_dir': root, 'cancel': threading.Event(), 'worker': None}
                    win._progress_queue.put((0, {'pct': 45, 'cur': 10, 'total': 50, 'track': 'Other File Downloading', 'speed': '5 MB/s'}))
                    win._drain_log_queue()
                    self.assertEqual(win.bottom_title.text(), 'Track Two')

                    # Switching to next track auto-reloads lyrics without clicking Letra again
                    win._play_next_track()
                    app.processEvents()
                    self.assertEqual(win.bottom_title.text(), 'Track One')
                    second_lbls = ' '.join(lb.text() for lb in win.np_lyrics_view._labels)
                    self.assertIn('first track', second_lbls)

                    # Clicking Back (⌄) returns cleanly to Músicas
                    win._toggle_now_playing_fullscreen()
                    app.processEvents()
                    self.assertEqual(win.stack.currentIndex(), mlm_app.TAB_LIBRARY)
                finally:
                    win.active_jobs.clear()
                    win.close()
                    app.processEvents()

    def test_amdnr_inspired_animations_and_zero_overhead_cleanup(self):
        import threading
        import time
        from PySide6.QtGui import QColor, QPixmap
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        with patch.object(mlm_app.MainWindow, '_refresh_deps', lambda self: None), \
             patch.object(mlm_app.MainWindow, 'refresh_history', lambda self: None):
            win = mlm_app.MainWindow()
            try:
                win.show()
                app.processEvents()

                # 1. AnimatedNavButton sidebar items
                self.assertTrue(all(isinstance(b, mlm_app.AnimatedNavButton) for b in win.nav_buttons))
                win._switch(mlm_app.TAB_EXPLORE)
                explore_btn = win.nav_buttons[win.nav_indices.index(mlm_app.TAB_EXPLORE)]
                deadline = time.monotonic() + 0.6
                while time.monotonic() < deadline and explore_btn.activeProgress < 0.99:
                    app.processEvents()
                    time.sleep(0.01)
                self.assertGreaterEqual(explore_btn.activeProgress, 0.9)

                # 2. PulsingStatusDot sync with active jobs
                self.assertTrue(hasattr(win, 'top_status_dot'))
                win.active_jobs[0] = {'svc': 'TIDAL', 'url': 'u', 'cancel': threading.Event(), 'worker': None}
                win._update_queue_summary()
                self.assertTrue(win.top_status_dot._pulsing)
                self.assertTrue(win.bottom_status_dot._pulsing)
                win.active_jobs.clear()
                win._update_queue_summary()
                self.assertFalse(win.bottom_status_dot._pulsing)

                # 3. AnimatedMixCard hover reveal in Explorar TIDAL
                win._populate_explore_mixes([
                    {'title': 'My Mix 01', 'url': 'https://tidal.com/mix/1', 'tracks_count': 50}
                ])
                self.assertFalse(win.explore_mixes_list.isHidden())
                card = win.explore_mixes_list.itemWidget(win.explore_mixes_list.item(0))
                self.assertIsInstance(card, mlm_app.AnimatedMixCard)
                card.hoverProgress = 1.0
                self.assertFalse(card.act_row.isHidden())
                card.hoverProgress = 0.0
                self.assertTrue(card.act_row.isHidden())

                # 4. AnimatedCoverLabel crossfade + clean page reveal teardown (zero FBO leak)
                self.assertIsInstance(win.np_cover_lbl, mlm_app.AnimatedCoverLabel)
                win._switch(mlm_app.TAB_NOW_PLAYING, record=False)
                p1 = QPixmap(64, 64)
                p1.fill(QColor('#112233'))
                p2 = QPixmap(64, 64)
                p2.fill(QColor('#00e5ff'))
                win.np_cover_lbl.setPixmap(p1)
                win.np_cover_lbl.setPixmap(p2)
                app.processEvents()

                win._animate_widget_reveal(win.np_drawer, duration=70, force=True)
                self.assertIsNotNone(win.np_drawer.graphicsEffect())
                dl = time.monotonic() + 0.5
                while time.monotonic() < dl and win.np_drawer.graphicsEffect() is not None:
                    app.processEvents()
                    time.sleep(0.01)
                self.assertIsNone(win.np_drawer.graphicsEffect())

                # 5. PowerampWaveformBar animation timer stops when idle
                win.lib_waveform.set_playing(True)
                self.assertTrue(win.lib_waveform._playing)
                win.lib_waveform.set_playing(False)
                self.assertFalse(win.lib_waveform._pulse_timer.isActive())
            finally:
                win.active_jobs.clear()
                win.close()
                app.processEvents()


if __name__ == '__main__':
    unittest.main()
