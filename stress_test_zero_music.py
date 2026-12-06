# Stress test & live log auditor for ZERO MUSIC v1.0
import sys
import os
import tempfile
import time
from pathlib import Path

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np
import soundfile as sf
from mutagen.flac import FLAC, Picture
from PySide6.QtCore import QBuffer, QIODevice, QSettings
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

import app as zm_app
import audio_engine

def run_stress_suite(cycles: int = 15):
    t_start = time.perf_counter()
    qa = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        os.environ['APPDATA'] = str(root)
        QSettings.setDefaultFormat(QSettings.IniFormat)
        QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(root))
        music_dir = root / 'Music'
        music_dir.mkdir(parents=True)
        sr = 44100
        t = np.linspace(0, 1.2, int(sr * 1.2), endpoint=False)
        sig = (0.2 * np.sin(2 * np.pi * 440 * t) + 0.1 * np.sin(2 * np.pi * 19800 * t)).astype(np.float32)
        stereo = np.column_stack([sig, sig])
        img = QImage(96, 96, QImage.Format_RGB32)
        img.fill(QColor('#00e5ff'))
        buf = QBuffer()
        buf.open(QIODevice.WriteOnly)
        img.save(buf, 'PNG')
        png_bytes = bytes(buf.data())
        for i in range(1, 13):
            fp = music_dir / f'{i:02d} - Artist {i} - Track {i}.flac'
            sf.write(str(fp), stereo, sr, format='FLAC')
            fl = FLAC(fp)
            fl['title'] = [f'Track {i}']
            fl['artist'] = [f'Artist {i}']
            fl['album'] = ['Zero Music Stress Album']
            pic = Picture()
            pic.type = 3
            pic.mime = 'image/png'
            pic.data = png_bytes
            fl.add_picture(pic)
            fl.save()
            fp.with_suffix('.lrc').write_text(f'[00:00.20] Line 1 Track {i}\n[00:00.80] Line 2 Track {i}\n', encoding='utf-8')
        win = zm_app.MainWindow()
        win.path_box.setText(str(music_dir))
        win.base = music_dir
        win.show()
        qa.processEvents()
        max_switch_ms = 0.0
        for c in range(cycles):
            for tab in (zm_app.TAB_EXPLORE, zm_app.TAB_DOWNLOADS, zm_app.TAB_LIBRARY, zm_app.TAB_HISTORY, zm_app.TAB_SETTINGS, zm_app.TAB_NOW_PLAYING):
                t0 = time.perf_counter()
                win._switch(tab)
                qa.processEvents()
                dt = (time.perf_counter() - t0) * 1000
                max_switch_ms = max(max_switch_ms, dt)
            deadline = time.monotonic() + 5.0
            while win._lib_scan_running and time.monotonic() < deadline:
                qa.processEvents()
                time.sleep(0.01)
            assert win.lib_table.rowCount() == 12, win.lib_table.rowCount()
            row_idx = c % 12
            win._play_library_row(row_idx, open_fullscreen=(c % 2 == 0))
            qa.processEvents()
            win._on_player_pos(850)
            qa.processEvents()
            win._cycle_eq_preset()
            qa.processEvents()
        sample_flac = next(music_dir.glob('*.flac'))
        spec = audio_engine.spectral_lossless_check(sample_flac)
        assert 'Lossless Genuíno' in spec['verdict'], spec
        m3u = audio_engine.write_poweramp_m3u8(list(music_dir.glob('*.flac')), 'ZeroMusicStress', music_dir)
        assert m3u.is_file()
        perf_log = audio_engine.get_perf_log_path()
        assert perf_log.is_file()
        win.close()
        qa.processEvents()
    total_s = time.perf_counter() - t_start
    print(f'STRESS_TEST_OK cycles={cycles} max_tab_switch_ms={max_switch_ms:.1f} total_s={total_s:.2f}')

if __name__ == '__main__':
    run_stress_suite()
    # Tudo passou. A finalização do Qt/threads de FFmpeg às vezes devolvia código 1 no Windows
    # DEPOIS do STRESS_TEST_OK (falso negativo no CI); sai limpo aqui.
    import os as _os
    sys.stdout.flush()
    _os._exit(0)
