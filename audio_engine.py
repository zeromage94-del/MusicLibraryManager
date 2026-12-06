"""Audio analysis, ReplayGain, LRC extraction, compact export, playlist preview, and ISRC matching."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as futures_wait
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

NO_WINDOW = (getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'BELOW_NORMAL_PRIORITY_CLASS', 0x00004000)) if os.name == 'nt' else 0
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
import threading

import certifi
import numpy as np
import requests
from requests.adapters import HTTPAdapter
import soundfile as sf
import ssl

_STD_URLOPEN = urlopen
_HTTP_TLS = threading.local()
_SSL_LOCK = threading.Lock()
_SHARED_SSL_CTX = None
_PERF_LOCK = threading.Lock()


def get_perf_log_path() -> Path:
    base = Path(os.environ.get('APPDATA') or Path.home()) / 'ZeroMusic'
    return base / 'performance.log'


def log_perf(event: str, **fields) -> None:
    """Append a structured timestamped line to performance.log (auto-rotates at 512 KB)."""
    from datetime import datetime
    try:
        lp = get_perf_log_path()
        lp.parent.mkdir(parents=True, exist_ok=True)
        extras = ' '.join(f'{k}={v}' for k, v in fields.items() if v != '' and v is not None)
        line = f'[{datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]}] {event}' + (f' | {extras}' if extras else '') + '\n'
        try:
            from library_tools import redact_secrets
            line = redact_secrets(line)
        except Exception:
            pass
        with _PERF_LOCK:
            if lp.is_file() and lp.stat().st_size > 524288:
                try:
                    lp.replace(lp.with_suffix('.log.bak'))
                except OSError:
                    pass
            with lp.open('a', encoding='utf-8') as fh:
                fh.write(line)
    except Exception:
        pass


import queue as _queue
_CA_PEM_DATA: str | None = None
_ALL_SSL_CONTEXTS: list[ssl.SSLContext] = []
_SSL_CTX_POOL: _queue.LifoQueue[ssl.SSLContext] = _queue.LifoQueue()
_ALL_PERMANENT_SESSIONS: list[requests.Session] = []
_AVAILABLE_SESSIONS: _queue.LifoQueue[requests.Session] = _queue.LifoQueue()


def _alloc_ssl_ctx() -> ssl.SSLContext:
    global _CA_PEM_DATA
    with _SSL_LOCK:
        if _CA_PEM_DATA is None:
            _CA_PEM_DATA = Path(certifi.where()).read_text(encoding='ascii')
        ctx = ssl.create_default_context(cadata=_CA_PEM_DATA)
        _ALL_SSL_CONTEXTS.append(ctx)
        return ctx


def init_global_session_pool(ctx_count: int = 64, sess_count: int = 32) -> None:
    """Pre-allocate SSLContexts and HTTP sessions on the main thread so worker threads NEVER call create_default_context."""
    if _ALL_PERMANENT_SESSIONS:
        return
    with _SSL_LOCK:
        if _ALL_PERMANENT_SESSIONS:
            return
        global _CA_PEM_DATA
        if _CA_PEM_DATA is None:
            _CA_PEM_DATA = Path(certifi.where()).read_text(encoding='ascii')
        for _ in range(ctx_count):
            ctx = ssl.create_default_context(cadata=_CA_PEM_DATA)
            _ALL_SSL_CONTEXTS.append(ctx)
            _SSL_CTX_POOL.put_nowait(ctx)
    for _ in range(sess_count):
        s = requests.Session()
        ad_https = SharedTLSAdapter(pool_connections=8, pool_maxsize=8)
        ad_http = HTTPAdapter(pool_connections=8, pool_maxsize=8)
        s.mount('https://', ad_https)
        s.mount('http://', ad_http)
        def _recycle(s_ref=s):
            try:
                s_ref.headers.pop('Authorization', None)
                _AVAILABLE_SESSIONS.put_nowait(s_ref)
            except Exception:
                pass
        s.close = _recycle
        _ALL_PERMANENT_SESSIONS.append(s)
        _AVAILABLE_SESSIONS.put_nowait(s)


def get_shared_ssl_context():
    global _SHARED_SSL_CTX
    if _SHARED_SSL_CTX is None:
        _SHARED_SSL_CTX = _alloc_ssl_ctx()
    return _SHARED_SSL_CTX


class SharedTLSAdapter(HTTPAdapter):
    """HTTPAdapter using pre-allocated never-GCd SSLContext objects (zero worker-thread OpenSSL context creation)."""

    def init_poolmanager(self, *args, **kwargs):
        try:
            ctx = _SSL_CTX_POOL.get_nowait()
        except _queue.Empty:
            ctx = _alloc_ssl_ctx()
        self._leased_ctx = ctx
        kwargs['ssl_context'] = ctx
        return super().init_poolmanager(*args, **kwargs)

    def close(self):
        ctx = getattr(self, '_leased_ctx', None)
        if ctx is not None:
            self._leased_ctx = None
            try:
                _SSL_CTX_POOL.put_nowait(ctx)
            except Exception:
                pass
        super().close()

    def cert_verify(self, conn, url, verify, cert):
        if verify is True:
            conn.cert_reqs = 'CERT_REQUIRED'
            conn.ca_certs = None
            return
        super().cert_verify(conn, url, verify, cert)


def make_pooled_session(pool_size: int = 8, session_cls=requests.Session) -> requests.Session:
    if session_cls is requests.Session:
        try:
            return _AVAILABLE_SESSIONS.get_nowait()
        except _queue.Empty:
            pass
    s = session_cls()
    ad_https = SharedTLSAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
    ad_http = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
    s.mount('https://', ad_https)
    s.mount('http://', ad_http)
    return s


def _get_pooled_session() -> requests.Session:
    s = getattr(_HTTP_TLS, 'session', None)
    if s is None:
        s = make_pooled_session(8)
        _HTTP_TLS.session = s
    return s

from flac_matcher import export_spotify_playlist, norm
from playlist_api import identify_media_url

AUDIO_EXTS = frozenset({'.flac', '.m4a', '.opus', '.mp3', '.ogg', '.wav'})
_SPOTIFY_PATHFINDER_HASHES = {
    'fetchPlaylist': '21ea11a6ac75a5f3e01fd365d29c18e0a4a8b7dc09f89bbb5d73910190c6acaf',
    'getAlbum': '0b6ce3511e1b02e4a40fa95440f992acbe85080eb308af9194322d708fc1914f',
}
_VARIANT_WORDS = frozenset({'remix', 'karaoke', 'cover', 'tribute', 'instrumental', 'acapella', 'acoustic', 'live', 'sped', 'slowed'})
_BASE_SUFFIX_RE = re.compile(
    r'\s*(?:'
    r'-\s*(?:remaster(?:ed)?(?:\s+\d{4})?|\d{4}\s+remaster(?:ed)?|album version|original version|radio edit|single version|explicit|clean|from\s+"[^"]*"|spider-man:.*|soundtrack.*)'
    r'|\((?:feat\.|ft\.|with|remaster(?:ed)?|\d{4}\s+remaster|from\s+"[^"]*")[^)]*\)'
    r'|\[[^\]]*(?:remaster|version|edit|from)[^\]]*\]'
    r')\s*$',
    re.I,
)


def _read_pcm_slice(filepath: Path, ffmpeg_bin: str | None = None, max_seconds: int = 30) -> tuple[np.ndarray, int]:
    """Load mono PCM float samples (<= max_seconds) directly via soundfile or via ffmpeg WAV decode."""
    ext = filepath.suffix.lower()
    if ext in ('.flac', '.wav', '.ogg'):
        try:
            with sf.SoundFile(str(filepath)) as handle:
                sr = int(handle.samplerate)
                total = len(handle)
                start = min(max(0, total // 4), max(0, total - sr * max_seconds))
                handle.seek(start)
                data = handle.read(frames=sr * max_seconds, dtype='float32', always_2d=True)
                return data.mean(axis=1), sr
        except Exception:
            pass
    if not ffmpeg_bin:
        raise ValueError('FFmpeg indisponível para decodificar arquivo para análise espectral.')
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / 'slice.wav'
        cmd = [
            ffmpeg_bin, '-y', '-v', 'error', '-ss', '15', '-t', str(max_seconds),
            '-i', str(filepath), '-ac', '1', '-f', 'wav', str(wav),
        ]
        res = subprocess.run(cmd, capture_output=True, creationflags=NO_WINDOW)
        if res.returncode != 0 or not wav.is_file() or wav.stat().st_size < 1000:
            # Short track fallback from 0s
            cmd[5] = '0'
            res = subprocess.run(cmd, capture_output=True, creationflags=NO_WINDOW)
        if res.returncode != 0 or not wav.is_file():
            raise ValueError('Falha ao decodificar áudio para análise espectral.')
        data, sr = sf.read(str(wav), dtype='float32', always_2d=True)
        return data.mean(axis=1), int(sr)


def spectral_lossless_check(filepath: Path, ffmpeg_bin: str | None = None) -> dict:
    """Estimate real high-frequency cutoff to flag lossy-to-FLAC upscales."""
    if not filepath.is_file():
        raise FileNotFoundError(filepath)
    ext = filepath.suffix.lower()
    samples, sr = _read_pcm_slice(filepath, ffmpeg_bin=ffmpeg_bin)
    if len(samples) < 4096 or sr < 32000:
        return {'verdict': 'Amostra curta', 'cutoff_khz': round(sr / 2000, 1), 'ratio_db': -99.0}

    win_size = 8192
    hop = 4096
    window = np.hanning(win_size)
    acc = np.zeros(win_size // 2 + 1, dtype=np.float64)
    count = 0
    for start in range(0, len(samples) - win_size + 1, hop):
        seg = samples[start:start + win_size] * window
        spec = np.abs(np.fft.rfft(seg)) ** 2
        acc += spec
        count += 1
    if count == 0:
        return {'verdict': 'Amostra curta', 'cutoff_khz': 0.0, 'ratio_db': -99.0}
    psd = acc / count
    freqs = np.fft.rfftfreq(win_size, 1.0 / sr)

    def band_db(lo: float, hi: float) -> float:
        mask = (freqs >= lo) & (freqs < hi)
        if not np.any(mask):
            return -120.0
        val = float(np.mean(psd[mask]))
        return float(10.0 * np.log10(max(val, 1e-18)))

    mid_db = band_db(2000, 10000)
    b16_18 = band_db(16000, 18000)
    b18_20 = band_db(18000, 20000)
    b20_plus = band_db(20000, min(22050, sr * 0.49))

    # Determine effective cutoff frequency relative to mid-band reference
    if b20_plus - mid_db > -58.0:
        cutoff = round(min(22.05, sr / 2000.0), 1)
    elif b18_20 - mid_db > -60.0:
        cutoff = 19.5
    elif b16_18 - mid_db > -62.0:
        cutoff = 17.5
    else:
        cutoff = 15.8

    if ext != '.flac':
        verdict = f'Lossy ({ext[1:].upper()} ~{cutoff} kHz)'
    elif cutoff >= 19.5:
        verdict = f'Lossless Genuíno ({cutoff} kHz)'
    elif cutoff >= 17.0:
        verdict = f'Atenção (~{cutoff} kHz)'
    else:
        verdict = f'Suspeita de Upscale (~{cutoff} kHz)'

    return {'verdict': verdict, 'cutoff_khz': cutoff, 'ratio_db': round(b20_plus - mid_db, 1)}


def apply_replaygain(filepath: Path, ffmpeg_bin: str | None = None, target_lufs: float = -18.0) -> tuple[float, float] | None:
    """Measure EBU R128 loudness via ffmpeg and store standard REPLAYGAIN_TRACK_* tags without re-encoding."""
    if not ffmpeg_bin or not filepath.is_file():
        return None
    cmd = [ffmpeg_bin, '-nostats', '-i', str(filepath), '-af', 'ebur128=peak=true', '-f', 'null', '-']
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=45, errors='replace', creationflags=NO_WINDOW)
    text = (res.stderr or '') + '\n' + (res.stdout or '')
    m_i = re.findall(r'I:\s*(-?\d+(?:\.\d+)?)\s*LUFS', text)
    m_p = re.findall(r'Peak:\s*(-?\d+(?:\.\d+)?)\s*dBFS', text)
    if not m_i:
        return None
    lufs = float(m_i[-1])
    gain_db = round(target_lufs - lufs, 2)
    peak_db = float(m_p[-1]) if m_p else -1.0
    peak_lin = round(min(1.0, 10 ** (peak_db / 20.0)), 6)

    gain_str = f'{gain_db:+.2f} dB'
    peak_str = f'{peak_lin:.6f}'
    ext = filepath.suffix.lower()
    try:
        if ext in ('.flac', '.opus', '.ogg'):
            from mutagen import File
            tag = File(filepath)
            if tag is not None:
                tag['REPLAYGAIN_TRACK_GAIN'] = [gain_str]
                tag['REPLAYGAIN_TRACK_PEAK'] = [peak_str]
                tag.save()
                return gain_db, peak_lin
        elif ext == '.mp3':
            from mutagen.id3 import ID3, TXXX, ID3NoHeaderError
            try:
                id3 = ID3(filepath)
            except ID3NoHeaderError:
                id3 = ID3()
            id3.add(TXXX(encoding=3, desc='REPLAYGAIN_TRACK_GAIN', text=gain_str))
            id3.add(TXXX(encoding=3, desc='REPLAYGAIN_TRACK_PEAK', text=peak_str))
            id3.save(filepath)
            return gain_db, peak_lin
        elif ext == '.m4a':
            from mutagen.mp4 import MP4, MP4FreeForm
            mp4 = MP4(filepath)
            if mp4.tags is None:
                mp4.add_tags()
            mp4.tags['----:com.apple.iTunes:replaygain_track_gain'] = [MP4FreeForm(gain_str.encode('utf-8'))]
            mp4.tags['----:com.apple.iTunes:replaygain_track_peak'] = [MP4FreeForm(peak_str.encode('utf-8'))]
            mp4.save()
            return gain_db, peak_lin
    except Exception:
        return None
    return None


def extract_lyrics_to_lrc(filepath: Path) -> Path | None:
    """Export embedded lyrics tag from an audio file into a sibling .lrc file if present."""
    if not filepath.is_file():
        return None
    lyrics = ''
    try:
        from mutagen import File
        tag = File(filepath)
        if tag and tag.tags:
            for key in ('LYRICS', 'lyrics', 'UNSYNCEDLYRICS', '©lyr'):
                val = tag.tags.get(key)
                if isinstance(val, list) and val:
                    lyrics = str(val[0]).strip()
                    break
                if isinstance(val, str) and val.strip():
                    lyrics = val.strip()
                    break
            if not lyrics:
                for k, v in tag.tags.items():
                    if str(k).startswith('USLT') and hasattr(v, 'text') and str(v.text).strip():
                        lyrics = str(v.text).strip()
                        break
    except Exception:
        return None
    if not lyrics:
        return None
    lrc = filepath.with_suffix('.lrc')
    lrc.write_text(lyrics + '\n', encoding='utf-8')
    return lrc


def export_compact_copy(files: list[Path], dest_dir: Path, codec: str = 'opus',
                        bitrate: str = '160k', ffmpeg_bin: str | None = None) -> list[Path]:
    """Transcode selected audio files concurrently into mobile/watch-ready format keeping tags and cover."""
    if not ffmpeg_bin:
        raise ValueError('FFmpeg não encontrado para conversão compacta.')
    dest_dir.mkdir(parents=True, exist_ok=True)
    c_low = (codec or 'opus').lower()
    if c_low == 'mp3':
        ext, enc = '.mp3', 'libmp3lame'
        extra = ['-ar', '44100', '-id3v2_version', '3']
    elif c_low == 'opus':
        ext, enc = '.opus', 'libopus'
        extra = []
    else:
        ext, enc = '.m4a', 'aac'
        extra = []

    todo = [src for src in files if src.is_file() and src.suffix.lower() in AUDIO_EXTS]

    def convert_one(src: Path) -> Path | None:
        out = dest_dir / f'{src.stem}{ext}'
        if out.exists() and out.stat().st_size > 0:
            return out
        cmd = [
            ffmpeg_bin, '-y', '-v', 'error', '-i', str(src),
            '-map', '0:a', '-map', '0:v?',
            '-c:a', enc, '-b:a', bitrate,
            *extra,
            '-c:v', 'mjpeg' if c_low == 'mp3' else 'copy',
            '-map_metadata', '0',
            str(out),
        ]
        res = subprocess.run(cmd, capture_output=True, creationflags=NO_WINDOW)
        if res.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
            cmd_fb = [ffmpeg_bin, '-y', '-v', 'error', '-i', str(src), '-vn', '-c:a', enc, '-b:a', bitrate, *extra, '-map_metadata', '0', str(out)]
            subprocess.run(cmd_fb, capture_output=True, creationflags=NO_WINDOW)
        if out.is_file() and out.stat().st_size > 0:
            return out
        return None

    if len(todo) <= 1:
        created = [p for p in (convert_one(s) for s in todo) if p is not None]
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(todo))) as pool:
            created = [p for p in pool.map(convert_one, todo) if p is not None]
    return created


def _tidal_get_json(path_and_query: str, token: str, timeout: int = 12) -> dict:
    import time
    url = f'https://api.tidal.com/v1/{path_and_query.lstrip("/")}'
    headers = {'Authorization': f'Bearer {token}', 'Accept': 'application/json', 'User-Agent': 'MusicLibraryManager/0.7'}
    last_exc = None
    for attempt in range(3):
        if urlopen is _STD_URLOPEN:
            try:
                resp = _get_pooled_session().get(url, headers=headers, timeout=timeout)
                if resp.status_code == 429 and attempt < 2:
                    time.sleep(0.55 * (attempt + 1))
                    continue
                if resp.status_code >= 400:
                    raise ValueError(f'TIDAL API HTTP {resp.status_code}')
                return resp.json()
            except requests.RequestException as exc:
                raise ValueError(f'Falha de conexão com TIDAL: {exc}') from exc
        else:
            req = Request(url, headers=headers, method='GET')
            try:
                with urlopen(req, timeout=timeout) as resp:
                    return json.loads(resp.read().decode('utf-8', 'replace'))
            except HTTPError as exc:
                if exc.code == 429 and attempt < 2:
                    time.sleep(0.55 * (attempt + 1))
                    last_exc = exc
                    continue
                raise ValueError(f'TIDAL API HTTP {exc.code}') from exc
            except (URLError, TimeoutError, OSError) as exc:
                raise ValueError(f'Falha de conexão com TIDAL: {exc}') from exc
    raise ValueError('TIDAL API HTTP 429') from last_exc


def _parse_spotify_resource(url: str) -> tuple[str, str] | None:
    segs = [s for s in urlsplit(url.strip()).path.split('/') if s]
    if segs and segs[0].lower().startswith('intl-'):
        segs = segs[1:]
    if len(segs) < 2 or segs[0].lower() not in ('playlist', 'album', 'track'):
        return None
    return segs[0].lower(), segs[1]


def _refresh_spotify_pathfinder_hash(op_name: str, html: str = '', timeout: int = 8) -> str:
    """Refresh a Spotify GraphQL persistedQuery sha256Hash from live open.spotify.com bundles."""
    pat = re.compile(rf'"{re.escape(op_name)}"[^}}]{{0,140}}"([0-9a-f]{{64}})"')
    js_urls = re.findall(r'https://[^"\']+?\.js', html) if html else []
    if not js_urls:
        try:
            req = Request('https://open.spotify.com/', headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
            with urlopen(req, timeout=timeout) as resp:
                js_urls = re.findall(r'https://open\.spotifycdn\.com/cdn/build/[^"\']+\.js', resp.read().decode('utf-8', 'replace'))
        except Exception:
            return ''
    for jurl in js_urls[:12]:
        try:
            with urlopen(Request(jurl, headers={'User-Agent': 'Mozilla/5.0'}), timeout=timeout) as resp:
                m = pat.search(resp.read().decode('utf-8', 'replace'))
                if m:
                    _SPOTIFY_PATHFINDER_HASHES[op_name] = m.group(1)
                    return m.group(1)
        except Exception:
            continue
    return ''


def _fetch_spotify_pathfinder_preview(kind: str, res_id: str, emb_html: str = '', tok: str = '', timeout: int = 12) -> dict | None:
    """Paginate full Spotify playlists and albums (>100 tracks) via Spotify Web Pathfinder GraphQL."""
    if kind not in ('playlist', 'album'):
        return None
    op_name = 'fetchPlaylist' if kind == 'playlist' else 'getAlbum'
    if not tok:
        if not emb_html:
            try:
                req = Request(f'https://open.spotify.com/embed/{kind}/{res_id}', headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
                with urlopen(req, timeout=timeout) as resp:
                    emb_html = resp.read().decode('utf-8', 'replace')
            except Exception:
                return None
        m_tok = re.search(r'"accessToken":"([^"]+)"', emb_html)
        if not m_tok:
            return None
        tok = m_tok.group(1)

    sha = _SPOTIFY_PATHFINDER_HASHES.get(op_name, '')
    if not sha:
        return None

    def query_page(offset: int, qhash: str) -> dict:
        variables = (
            {'uri': f'spotify:playlist:{res_id}', 'offset': offset, 'limit': 100, 'enableWatchFeedEntrypoint': False}
            if kind == 'playlist'
            else {'uri': f'spotify:album:{res_id}', 'locale': '', 'offset': offset, 'limit': 100}
        )
        body = json.dumps({
            'variables': variables,
            'operationName': op_name,
            'extensions': {'persistedQuery': {'version': 1, 'sha256Hash': qhash}},
        }).encode('utf-8')
        req = Request(
            'https://api-partner.spotify.com/pathfinder/v2/query',
            data=body,
            headers={
                'Authorization': f'Bearer {tok}',
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'app-platform': 'WebPlayer',
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
            },
            method='POST',
        )
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8', 'replace'))

    tracks: list[dict] = []
    title = f'Spotify {kind}'
    offset = 0
    refreshed = False
    while offset < 10000:
        try:
            payload = query_page(offset, sha)
        except Exception:
            return None
        if payload.get('errors') and not refreshed:
            refreshed = True
            new_sha = _refresh_spotify_pathfinder_hash(op_name, emb_html, timeout=8)
            if new_sha and new_sha != sha:
                sha = new_sha
                try:
                    payload = query_page(offset, sha)
                except Exception:
                    return None
        data_root = payload.get('data') or {}
        if kind == 'playlist':
            root = data_root.get('playlistV2') or {}
            if offset == 0:
                title = str(root.get('name') or title)
            block = root.get('content') or {}
            total = int(block.get('totalCount') or 0)
            items = block.get('items') or []
            for it in items:
                td = ((it.get('itemV2') or {}).get('data') or {})
                if td.get('__typename') != 'Track':
                    continue
                uri = str(td.get('uri') or '')
                tid = uri.split(':')[-1] if uri.startswith('spotify:track:') else ''
                arts = ', '.join(
                    str((a.get('profile') or {}).get('name') or '')
                    for a in ((td.get('artists') or {}).get('items') or [])
                    if (a.get('profile') or {}).get('name')
                )
                dur_ms = int((td.get('trackDuration') or {}).get('totalMilliseconds') or 0)
                tracks.append({
                    'index': len(tracks) + 1,
                    'title': str(td.get('name') or f'Faixa {len(tracks) + 1}'),
                    'artist': arts,
                    'album': str((td.get('albumOfTrack') or {}).get('name') or ''),
                    'duration_s': dur_ms // 1000,
                    'isrc': '',
                    'quality': 'Spotify HQ (ou TIDAL FLAC)',
                    'url': f'https://open.spotify.com/track/{tid}' if tid else f'https://open.spotify.com/{kind}/{res_id}',
                })
        else:
            root = data_root.get('albumUnion') or {}
            if offset == 0:
                title = str(root.get('name') or title)
            block = root.get('tracksV2') or root.get('tracks') or {}
            total = int(block.get('totalCount') or 0)
            items = block.get('items') or []
            for it in items:
                td = it.get('track') or it
                uri = str(td.get('uri') or '')
                tid = uri.split(':')[-1] if uri.startswith('spotify:track:') else ''
                arts = ', '.join(
                    str((a.get('profile') or {}).get('name') or '')
                    for a in ((td.get('artists') or {}).get('items') or [])
                    if (a.get('profile') or {}).get('name')
                )
                dur_ms = int((td.get('duration') or {}).get('totalMilliseconds') or 0)
                tracks.append({
                    'index': len(tracks) + 1,
                    'title': str(td.get('name') or f'Faixa {len(tracks) + 1}'),
                    'artist': arts,
                    'album': title,
                    'duration_s': dur_ms // 1000,
                    'isrc': '',
                    'quality': 'Spotify HQ (ou TIDAL FLAC)',
                    'url': f'https://open.spotify.com/track/{tid}' if tid else f'https://open.spotify.com/{kind}/{res_id}',
                })
        offset += len(items)
        if not items or (total and offset >= total):
            break
    if not tracks:
        return None
    return {'title': title, 'source': 'Spotify', 'tracks': tracks}


def _fetch_spotify_embed_preview(url: str, timeout: int = 12) -> dict | None:
    """Fast, zero-CMD, login-free Spotify playlist/album/track parser via Spotify embed JSON."""
    parsed = _parse_spotify_resource(url)
    if not parsed:
        return None
    kind, res_id = parsed
    emb_url = f'https://open.spotify.com/embed/{kind}/{res_id}'
    req = Request(emb_url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}, method='GET')
    try:
        with urlopen(req, timeout=timeout) as resp:
            html = resp.read().decode('utf-8', 'replace')
    except Exception:
        return None
    m_tok = re.search(r'"accessToken":"([^"]+)"', html)
    if m_tok and kind in ('playlist', 'album'):
        full = _fetch_spotify_pathfinder_preview(kind, res_id, emb_html=html, tok=m_tok.group(1), timeout=timeout)
        if full and full.get('tracks'):
            return full
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return None
    ent = data.get('props', {}).get('pageProps', {}).get('state', {}).get('data', {}).get('entity', {})
    if not isinstance(ent, dict):
        return None
    title = str(ent.get('name') or ent.get('title') or f'Spotify {kind}')
    tlist = ent.get('trackList') or []
    tracks: list[dict] = []
    if kind == 'track' and not tlist and ent.get('title'):
        art = ', '.join(a.get('name', '') for a in (ent.get('artists') or []) if a.get('name')) or str(ent.get('subtitle') or '')
        tracks.append({
            'index': 1,
            'title': str(ent.get('title') or title),
            'artist': art,
            'album': '',
            'duration_s': int((ent.get('duration') or 0) // 1000),
            'isrc': '',
            'quality': 'Spotify HQ (ou TIDAL FLAC via ISRC)',
            'url': f'https://open.spotify.com/track/{res_id}',
        })
    else:
        for idx, item in enumerate(tlist, start=1):
            uri = str(item.get('uri') or '')
            tid = uri.split(':')[-1] if uri.startswith('spotify:track:') else ''
            t_url = f'https://open.spotify.com/track/{tid}' if tid else url
            tracks.append({
                'index': idx,
                'title': str(item.get('title') or f'Faixa {idx}'),
                'artist': str(item.get('subtitle') or ''),
                'album': title if kind == 'album' else '',
                'duration_s': int((item.get('duration') or 0) // 1000),
                'isrc': '',
                'quality': 'Spotify HQ (ou TIDAL FLAC via ISRC)',
                'url': t_url,
            })
    if not tracks:
        return None
    return {'title': title, 'source': 'Spotify', 'tracks': tracks}


def fetch_playlist_preview(url: str, tidal_token: str = '', country_code: str = 'BR',
                           spotdl_bin: str | None = None, ytdlp_bin: str | None = None) -> dict:
    """Fetch track list preview for TIDAL, Spotify, YouTube Music, Bandcamp or SoundCloud URLs."""
    svc, ident = identify_media_url(url)
    if not svc:
        raise ValueError(ident)

    if svc == 'TIDAL':
        if not tidal_token:
            raise ValueError('Configure o Token TIDAL para pré-visualizar faixas do TIDAL.')
        cc = (country_code or 'BR').strip().upper()
        parts = [s for s in urlsplit(ident).path.split('/') if s]
        if parts and parts[0].lower() in ('browse', 'view'):
            parts = parts[1:]
        kind, res_id = parts[0].lower(), parts[1]
        tracks: list[dict] = []
        title = f'TIDAL {kind}'
        hero_cov = ''
        if kind == 'playlist':
            meta = _tidal_get_json(f'playlists/{res_id}?countryCode={cc}', tidal_token)
            title = str(meta.get('title') or title)
            hero_cov = _tidal_img_url(str(meta.get('squareImage') or meta.get('image') or ''), 640)
            offset = 0
            while offset < 10000:
                page = _tidal_get_json(f'playlists/{res_id}/items?countryCode={cc}&limit=100&offset={offset}', tidal_token)
                items = page.get('items') or []
                for idx, entry in enumerate(items, start=offset + 1):
                    t = entry.get('item') or entry
                    if not t.get('id'):
                        continue
                    alb = t.get('album') or {}
                    tracks.append({
                        'index': idx,
                        'title': str(t.get('title') or ''),
                        'artist': str((t.get('artist') or {}).get('name') or ''),
                        'album': str(alb.get('title') or ''),
                        'duration_s': int(t.get('duration') or 0),
                        'isrc': str(t.get('isrc') or ''),
                        'quality': str(t.get('audioQuality') or ''),
                        'url': f'https://tidal.com/track/{t["id"]}',
                        'cover_url': _tidal_img_url(str(alb.get('cover') or ''), 160),
                    })
                if len(items) < 100:
                    break
                offset += 100
        elif kind == 'album':
            meta = _tidal_get_json(f'albums/{res_id}?countryCode={cc}', tidal_token)
            title = str(meta.get('title') or title)
            hero_cov = _tidal_img_url(str(meta.get('cover') or ''), 640)
            cov_small = _tidal_img_url(str(meta.get('cover') or ''), 160)
            page = _tidal_get_json(f'albums/{res_id}/tracks?countryCode={cc}&limit=100', tidal_token)
            for idx, t in enumerate(page.get('items') or [], start=1):
                tracks.append({
                    'index': idx,
                    'title': str(t.get('title') or ''),
                    'artist': str((t.get('artist') or {}).get('name') or ''),
                    'album': title,
                    'duration_s': int(t.get('duration') or 0),
                    'isrc': str(t.get('isrc') or ''),
                    'quality': str(t.get('audioQuality') or ''),
                    'url': f'https://tidal.com/track/{t["id"]}',
                    'cover_url': cov_small,
                })
        elif kind == 'track':
            t = _tidal_get_json(f'tracks/{res_id}?countryCode={cc}', tidal_token)
            alb = t.get('album') or {}
            title = str(t.get('title') or title)
            hero_cov = _tidal_img_url(str(alb.get('cover') or ''), 640)
            tracks.append({
                'index': 1,
                'title': title,
                'artist': str((t.get('artist') or {}).get('name') or ''),
                'album': str(alb.get('title') or ''),
                'duration_s': int(t.get('duration') or 0),
                'isrc': str(t.get('isrc') or ''),
                'quality': str(t.get('audioQuality') or ''),
                'url': f'https://tidal.com/track/{t["id"]}',
                'cover_url': _tidal_img_url(str(alb.get('cover') or ''), 160),
            })
        elif kind == 'mix':
            page = _tidal_get_json(f'mixes/{res_id}/items?countryCode={cc}&limit=100', tidal_token)
            title = f'Mix TIDAL {res_id[:8]}'
            for idx, entry in enumerate(page.get('items') or [], start=1):
                t = entry.get('item') or entry
                if not t.get('id'):
                    continue
                alb = t.get('album') or {}
                cov_u = _tidal_img_url(str(alb.get('cover') or ''), 160)
                if not hero_cov and cov_u:
                    hero_cov = _tidal_img_url(str(alb.get('cover') or ''), 640)
                tracks.append({
                    'index': idx,
                    'title': str(t.get('title') or ''),
                    'artist': str((t.get('artist') or {}).get('name') or ''),
                    'album': str(alb.get('title') or ''),
                    'duration_s': int(t.get('duration') or 0),
                    'isrc': str(t.get('isrc') or ''),
                    'quality': str(t.get('audioQuality') or ''),
                    'url': f'https://tidal.com/track/{t["id"]}',
                    'cover_url': cov_u,
                })
        return {'title': title, 'source': 'TIDAL', 'tracks': tracks, 'cover_url': hero_cov}

    if svc == 'Spotify':
        fast = _fetch_spotify_embed_preview(ident)
        if fast and fast.get('tracks'):
            if len(fast['tracks']) == 100 and '/playlist/' in ident:
                fast['note'] = 'O embed público do Spotify retornou 100 faixas (fallback). Playlists completas usam paginação Web.'
            return fast
        if spotdl_bin:
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    meta_file = Path(tmp) / 'meta.spotdl'
                    songs = export_spotify_playlist(ident, spotdl_bin, meta_file, timeout=12)
                    if songs:
                        tracks = []
                        for idx, s in enumerate(songs, start=1):
                            tracks.append({
                                'index': idx,
                                'title': s.title,
                                'artist': s.artist,
                                'album': s.album,
                                'duration_s': int(s.duration or 0),
                                'isrc': s.isrc or '',
                                'quality': 'Spotify HQ (ou TIDAL FLAC)',
                                'url': s.url or ident,
                            })
                        return {'title': f'Spotify ({len(tracks)} faixas)', 'source': 'Spotify', 'tracks': tracks}
            except Exception:
                pass
        raise ValueError('Não foi possível ler a playlist do Spotify (verifique se o link é público).')

    if ytdlp_bin:
        res = subprocess.run(
            [ytdlp_bin, '--flat-playlist', '--dump-single-json', '--no-warnings', ident],
            capture_output=True, text=True, timeout=60, errors='replace', creationflags=NO_WINDOW,
        )
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            entries = data.get('entries') or ([data] if data.get('title') else [])
            tracks = []
            for idx, ent in enumerate(entries, start=1):
                t_url = str(ent.get('webpage_url') or ent.get('url') or ident)
                raw_artist = str(ent.get('artist') or ent.get('channel') or ent.get('uploader') or '')
                tracks.append({
                    'index': idx,
                    'title': str(ent.get('track') or ent.get('title') or f'Faixa {idx}'),
                    # Canais automáticos do YouTube Music terminam em " - Topic": isso não é parte do nome
                    'artist': re.sub(r'\s+-\s+Topic$', '', raw_artist).strip(),
                    # Prévia "flat" não traz o álbum: o nome da playlist só serve para exibição
                    'album': str(ent.get('album') or data.get('title') or ''),
                    'album_is_playlist': not ent.get('album'),
                    'duration_s': int(ent.get('duration') or 0),
                    'isrc': '',
                    'quality': svc,
                    'url': t_url,
                })
            return {'title': str(data.get('title') or svc), 'source': svc, 'tracks': tracks}

    raise ValueError(f'Pré-visualização indisponível para {svc}.')


def _candidate_field(c, name: str, default=None):
    return c.get(name, default) if isinstance(c, dict) else getattr(c, name, default)


def _candidate_artist_names(c) -> list[str]:
    names: list[str] = []
    c_art = _candidate_field(c, 'artist')
    if c_art is not None:
        n = str(_candidate_field(c_art, 'name') or '').strip()
        if n:
            names.append(n)
    c_arts = _candidate_field(c, 'artists') or []
    for a in c_arts:
        n = str(_candidate_field(a, 'name') or '').strip()
        if n and n not in names:
            names.append(n)
    return names


def _strip_chained_suffixes(text: str) -> str:
    cur = (text or '').strip()
    for _ in range(4):
        nxt = _BASE_SUFFIX_RE.sub('', cur).strip()
        if nxt == cur:
            break
        cur = nxt
    cur = re.sub(r'\s*\((?:with|feat\.?|ft\.?)[^)]*\)\s*', ' ', cur, flags=re.I).strip()
    cur = re.sub(r'\s*-\s*From\s+"[^"]*"\s*$', '', cur, flags=re.I).strip()
    return cur


def _candidate_quality_rank(c) -> int:
    """Rank TIDAL track releases: 0=HI_RES_LOSSLESS, 1=LOSSLESS, 2=other."""
    mm = _candidate_field(c, 'mediaMetadata')
    tags = (_candidate_field(mm, 'tags') or []) if mm is not None else []
    aq = str(_candidate_field(c, 'audioQuality') or '')
    if 'HIRES_LOSSLESS' in tags or aq == 'HI_RES_LOSSLESS':
        return 0
    if 'LOSSLESS' in tags or aq == 'LOSSLESS':
        return 1
    return 2


def _artist_matches(target_artist: str, cand_artist: str) -> bool:
    if not target_artist or not cand_artist:
        return True
    ca = norm(cand_artist)
    parts = [norm(p) for p in re.split(r',|&|\b(?:feat|ft)\.?\b', target_artist, flags=re.I) if p.strip()]
    return any(p and (p in ca or ca in p) for p in parts) or norm(target_artist) in ca


def _variant_mismatch(orig_title: str, cand_title: str) -> bool:
    ow = set(norm(orig_title).split())
    cw = set(norm(cand_title).split())
    return any(w in (cw - ow) for w in _VARIANT_WORDS)


def rank_tidal_candidates(candidates: list, title: str, artist: str = '', duration_s: int = 0,
                          isrc: str = '', exclude_id=None) -> list:
    """Return matching TIDAL track candidates ordered highest lossless quality first (Hi-Res > 16-bit)."""
    isrc_u = (isrc or '').strip().upper()
    t_exact = norm(title)
    t_base = norm(_strip_chained_suffixes(title or ''))
    t_core = norm(re.split(r'\s+-\s+', _strip_chained_suffixes(title or ''), maxsplit=1)[0])
    pool = [c for c in candidates if exclude_id is None or _candidate_field(c, 'id') != exclude_id]
    pool.sort(key=_candidate_quality_rank)

    matches: list = []
    seen_ids: set = set()

    def add(c):
        cid = _candidate_field(c, 'id')
        if cid not in seen_ids:
            seen_ids.add(cid)
            matches.append(c)

    if isrc_u:
        for c in pool:
            if str(_candidate_field(c, 'isrc') or '').strip().upper() == isrc_u:
                add(c)

    if t_exact or t_base or t_core:
        for mode in ('exact', 'base', 'core', 'relaxed'):
            for c in pool:
                ct_raw = str(_candidate_field(c, 'title') or '')
                c_ver = str(_candidate_field(c, 'version') or '').strip()
                ct_full = f'{ct_raw} - {c_ver}' if c_ver and c_ver.lower() not in ct_raw.lower() else ct_raw
                c_alb_obj = _candidate_field(c, 'album')
                c_alb_raw = str(_candidate_field(c_alb_obj, 'title') or '') if c_alb_obj is not None else ''
                if _variant_mismatch(title, ct_raw) or _variant_mismatch(title, c_alb_raw):
                    continue
                ct = norm(ct_raw)
                ct_full_n = norm(ct_full)
                ct_base = norm(_strip_chained_suffixes(ct_raw))
                ct_core = norm(re.split(r'\s+-\s+', _strip_chained_suffixes(ct_raw), maxsplit=1)[0])
                if mode == 'exact':
                    title_ok = ct == t_exact or ct_full_n == t_exact
                elif mode == 'base':
                    title_ok = bool(t_base) and (ct == t_base or ct_base == t_base)
                elif mode == 'core':
                    title_ok = bool(t_core) and (ct == t_core or ct_base == t_core or ct_core == t_core)
                else:
                    title_ok = bool(t_core) and len(t_core) >= 4 and (ct_core == t_core or t_core in ct_base or ct_base in t_core)
                if not title_ok:
                    continue
                cand_names = _candidate_artist_names(c)
                if cand_names and not any(_artist_matches(artist, cn) for cn in cand_names):
                    continue
                c_dur = int(_candidate_field(c, 'duration') or 0)
                max_delta = 30 if mode == 'exact' else (22 if mode == 'base' else (15 if mode == 'core' else 25))
                if duration_s == 0 or c_dur == 0 or abs(duration_s - c_dur) <= max_delta:
                    add(c)
    matches.sort(key=lambda c: (
        0 if (isrc_u and str(_candidate_field(c, 'isrc') or '').strip().upper() == isrc_u) else 1,
        _candidate_quality_rank(c),
        0 if norm(str(_candidate_field(c, 'title') or '')) == t_exact else 1,
    ))
    return matches


_TIDAL_V2_COOLDOWN_LOCK = threading.Lock()
_TIDAL_V2_COOLDOWN_UNTIL = 0.0


def search_tidal_v2_tracks(query: str, tidal_token: str, country_code: str = 'BR',
                           limit: int = 25, timeout: int = 8) -> list[dict]:
    """Search TIDAL tracks via v2/search with per-thread pooled TLS and adaptive 429 cooldown."""
    global _TIDAL_V2_COOLDOWN_UNTIL
    q_clean = (query or '').strip()
    if not q_clean or not tidal_token:
        return []
    cc = (country_code or 'BR').strip().upper()
    url = f'https://api.tidal.com/v2/search/?query={quote(q_clean)}&limit={int(limit)}&countryCode={cc}&types=TRACKS'
    sess = _get_pooled_session()
    headers = {'Authorization': f'Bearer {tidal_token}', 'Accept': 'application/json'}
    for attempt in range(4):
        wait_for = _TIDAL_V2_COOLDOWN_UNTIL - time.monotonic()
        if wait_for > 0:
            time.sleep(min(wait_for, 12.0))
        resp = sess.get(url, headers=headers, timeout=timeout)
        if resp.status_code == 429:
            ra_raw = resp.headers.get('Retry-After') or '0'
            try:
                ra = float(ra_raw)
            except ValueError:
                ra = 0.0
            pause = min(15.0, max(2.0 * (attempt + 1), ra if 0 < ra < 20 else 0.0))
            with _TIDAL_V2_COOLDOWN_LOCK:
                _TIDAL_V2_COOLDOWN_UNTIL = max(_TIDAL_V2_COOLDOWN_UNTIL, time.monotonic() + pause)
            continue
        if resp.status_code != 200:
            return []
        data = resp.json()
        return list((data.get('tracks') or {}).get('items') or [])
    return []


_MATCH_CACHE_LOCK = threading.Lock()
_MATCH_CACHE_MEM: dict[str, dict] = {}


def _load_match_cache() -> dict[str, dict]:
    if _MATCH_CACHE_MEM:
        return _MATCH_CACHE_MEM
    cp = get_perf_log_path().parent / "tidal_match_cache.json"
    if cp.is_file():
        try:
            data = json.loads(cp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _MATCH_CACHE_MEM.update(data)
        except Exception:
            pass
    return _MATCH_CACHE_MEM


def _save_match_cache() -> None:
    cp = get_perf_log_path().parent / "tidal_match_cache.json"
    try:
        cp.parent.mkdir(parents=True, exist_ok=True)
        with _MATCH_CACHE_LOCK:
            payload = dict(list(_MATCH_CACHE_MEM.items())[-5000:])
        cp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def match_tracks_to_tidal_flac(
    tracks: list[dict],
    tidal_token: str,
    country_code: str = 'BR',
    cancel_event: threading.Event | None = None,
) -> tuple[list[dict], int]:
    """Match Spotify/Web tracks to highest-resolution TIDAL FLAC releases via fast v1 search + persistent cache."""
    if not tidal_token:
        raise ValueError('Token TIDAL necessário para buscar equivalentes FLAC.')
    cc = (country_code or 'BR').strip().upper()
    cancel_ev = cancel_event or threading.Event()
    cache_map = _load_match_cache()
    cache_dirty = [False]

    def match_one(item: dict) -> dict:
        copy = dict(item)
        if cancel_ev.is_set():
            return copy
        if str(copy.get('url', '')).startswith('https://tidal.com/'):
            return copy
        isrc = str(copy.get('isrc') or '').strip().upper()
        title_s = str(copy.get('title') or '')
        artist_s = str(copy.get('artist') or '')
        dur = int(copy.get('duration_s') or 0)
        primary_art = re.split(r',|&|\b(?:feat|ft)\.?\b', artist_s, flags=re.I)[0].strip()
        base_title = _strip_chained_suffixes(title_s)
        core_title = re.split(r'\s+-\s+', base_title, maxsplit=1)[0].strip()
        cache_key = f"{cc}:{isrc or norm(primary_art)}:{norm(base_title or title_s)}"
        cached_hit = cache_map.get(cache_key)
        if cached_hit and cached_hit.get("id"):
            copy["id"] = str(cached_hit["id"])
            copy["url"] = f"https://tidal.com/track/{cached_hit['id']}"
            copy["source_override"] = "TIDAL"
            copy["quality"] = str(cached_hit.get("quality") or "LOSSLESS")
            copy["matched_tidal"] = True
            return copy
        queries = []
        for q in (
            f'{primary_art} {base_title}'.strip(),
            f'{artist_s} {title_s}'.strip(),
            f'{primary_art} {core_title}'.strip(),
        ):
            if q and q not in queries:
                queries.append(q)

        found = None
        for q_str in queries:
            if cancel_ev.is_set():
                return copy
            try:
                items = _fast_v1_track_search(q_str, tidal_token, country_code=cc, limit=18)
                if not items:
                    items = search_tidal_v2_tracks(q_str, tidal_token, country_code=cc, limit=15, timeout=6)
                ranked = rank_tidal_candidates(items, title_s, artist_s, duration_s=dur, isrc=isrc)
                if ranked:
                    found = ranked[0]
                    break
            except Exception:
                continue

        if found and found.get('id'):
            q_found = 'HI_RES_LOSSLESS' if _candidate_quality_rank(found) == 0 else str(found.get('audioQuality') or 'LOSSLESS')
            copy['id'] = str(found['id'])
            copy['url'] = f'https://tidal.com/track/{found["id"]}'
            copy['source_override'] = 'TIDAL'
            copy['quality'] = q_found
            copy['matched_tidal'] = True
            with _MATCH_CACHE_LOCK:
                cache_map[cache_key] = {"id": str(found["id"]), "quality": q_found}
                cache_dirty[0] = True
        return copy

    if len(tracks) <= 1:
        out = [match_one(t) for t in tracks]
    else:
        pool = ThreadPoolExecutor(max_workers=4)
        out = [dict(t) for t in tracks]
        try:
            fut_to_idx = {pool.submit(match_one, t): i for i, t in enumerate(tracks)}
            pending = set(fut_to_idx.keys())
            while pending:
                if cancel_ev.is_set():
                    for pf in pending:
                        pf.cancel()
                    break
                done_set, pending = futures_wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
                for fut in done_set:
                    idx = fut_to_idx[fut]
                    try:
                        out[idx] = fut.result()
                    except Exception:
                        pass
        finally:
            pool.shutdown(wait=not cancel_ev.is_set(), cancel_futures=True)
    if cache_dirty[0]:
        _save_match_cache()
    matched_count = sum(1 for c in out if c.get('matched_tidal'))
    return out, matched_count


_RE_YTDLP_ITEM = re.compile(r'Downloading item\s+(\d+)\s+of\s+(\d+)', re.I)
_RE_YTDLP_PCT = re.compile(r'\[download\]\s+(\d+(?:\.\d+)?)%.*?at\s+([^\s]+)', re.I)
_RE_TIDDL_SPEED = re.compile(r"Track\s+'([^']+)'.*?(\d+(?:\.\d+)?)\s*Mbps", re.I)
_RE_TIDDL_DONE = re.compile(r"'([^']+)'\s+•\s+(\d+(?:\.\d+)?)\s*Mbps", re.I)


def parse_progress_line(line: str) -> dict:
    """Extract track index/total, percentage, speed and track title from CLI stdout lines."""
    out = {'pct': None, 'speed': '', 'item_cur': None, 'item_tot': None, 'track': ''}
    m_it = _RE_YTDLP_ITEM.search(line)
    if m_it:
        cur, tot = int(m_it.group(1)), int(m_it.group(2))
        out['item_cur'], out['item_tot'] = cur, tot
        if tot > 0:
            out['pct'] = min(99, max(1, int((cur - 1) * 100 / tot)))
    m_pct = _RE_YTDLP_PCT.search(line)
    if m_pct:
        out['pct'] = int(float(m_pct.group(1)))
        out['speed'] = m_pct.group(2)
    m_td = _RE_TIDDL_DONE.search(line) or _RE_TIDDL_SPEED.search(line)
    if m_td:
        out['track'] = m_td.group(1)
        out['speed'] = f'{m_td.group(2)} Mbps'
    return out


class DownloadCache:
    """Lightweight anti-duplicate track/URL cache backed by JSON (thread-safe)."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, str] = {}
        self._lock = threading.RLock()
        self.load()

    def load(self) -> None:
        with self._lock:
            if self.path.is_file():
                try:
                    loaded = json.loads(self.path.read_text(encoding='utf-8'))
                    if isinstance(loaded, dict):
                        self.data = {str(k): str(v) for k, v in loaded.items()}
                except Exception:
                    self.data = {}

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Temp único por thread: dois downloads simultâneos não disputam o mesmo .tmp
            tmp = self.path.with_name(f'{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
            payload = json.dumps(self.data, indent=2, ensure_ascii=False)
            tmp.write_text(payload, encoding='utf-8')
            try:
                tmp.replace(self.path)
            except OSError:
                # Windows pode bloquear o replace por antivírus/indexador; tenta escrever direto
                try:
                    self.path.write_text(payload, encoding='utf-8')
                finally:
                    try:
                        tmp.unlink()
                    except OSError:
                        pass

    def has_valid(self, key: str) -> Path | None:
        with self._lock:
            p_str = self.data.get(key)
        if not p_str:
            return None
        p = Path(p_str)
        if p.is_file() and p.stat().st_size > 0:
            return p
        return None

    def put(self, key: str, filepath: Path) -> None:
        with self._lock:
            self.data[key] = str(filepath)
            self.save()

    def prune_missing(self) -> int:
        """Remove registros órfãos (arquivo apagado/movido). Retorna quantos saíram."""
        with self._lock:
            dead = [k for k, v in self.data.items() if not Path(v).is_file()]
            for k in dead:
                self.data.pop(k, None)
            if dead:
                self.save()
            return len(dead)


def copy_folder_to_device(src_dir: Path, dest_dir: Path) -> tuple[int, int]:
    """Copy audio files from src_dir to a mobile/USB folder, skipping already identical files."""
    if not src_dir.is_dir():
        raise FileNotFoundError(src_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    skipped = 0
    for p in sorted(src_dir.rglob('*')):
        if not p.is_file() or p.suffix.lower() not in AUDIO_EXTS:
            continue
        target = dest_dir / p.name
        if target.is_file() and target.stat().st_size == p.stat().st_size:
            skipped += 1
            continue
        shutil.copy2(p, target)
        copied += 1
    return copied, skipped


def extract_embedded_cover_bytes(filepath: Path) -> bytes:
    """Extract embedded album art bytes from FLAC/MP4/MP3/Ogg/Opus or sibling folder image."""
    if not filepath.is_file():
        return b''
    ext = filepath.suffix.lower()
    try:
        if ext == '.flac':
            from mutagen.flac import FLAC
            pics = getattr(FLAC(filepath), 'pictures', None) or []
            if pics and getattr(pics[0], 'data', None):
                return bytes(pics[0].data)
        elif ext in ('.m4a', '.mp4'):
            from mutagen.mp4 import MP4
            covr = (MP4(filepath).tags or {}).get('covr') or []
            if covr:
                return bytes(covr[0])
        elif ext == '.mp3':
            from mutagen.id3 import ID3
            id3 = ID3(filepath)
            apics = id3.getall('APIC')
            if apics and getattr(apics[0], 'data', None):
                return bytes(apics[0].data)
        else:
            from mutagen import File
            tag = File(filepath)
            if tag and tag.tags:
                import base64 as _b64
                from mutagen.flac import Picture
                mbp = tag.tags.get('metadata_block_picture') or []
                if mbp:
                    pic = Picture(_b64.b64decode(mbp[0]))
                    if getattr(pic, 'data', None):
                        return bytes(pic.data)
    except Exception:
        pass
    for cand in (filepath.with_suffix('.jpg'), filepath.with_suffix('.png'), filepath.parent / 'cover.jpg', filepath.parent / 'folder.jpg'):
        try:
            if cand.is_file() and cand.stat().st_size > 0:
                return cand.read_bytes()
        except OSError:
            pass
    return b''


def _run_powershell_sta_json(script_body: str, timeout: int = 120):
    """Execute a hidden Windows PowerShell STA script and parse stdout JSON cleanly."""
    if os.name != 'nt':
        return None
    full_script = '[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n' + script_body
    with tempfile.NamedTemporaryFile('w', suffix='.ps1', encoding='utf-8-sig', delete=False) as tf:
        tf.write(full_script)
        ps_path = Path(tf.name)
    try:
        proc = subprocess.run(
            ['powershell.exe', '-NoProfile', '-NonInteractive', '-STA', '-ExecutionPolicy', 'Bypass', '-File', str(ps_path)],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=timeout, creationflags=NO_WINDOW,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or f'PowerShell rc={proc.returncode}').strip())
        out = (proc.stdout or '').strip()
        return json.loads(out) if out else None
    finally:
        ps_path.unlink(missing_ok=True)


_MTP_RESOLVE_PS = r"""
function Resolve-MtpFolder([string[]]$chain) {
  $sh = New-Object -ComObject Shell.Application
  $cur = $sh.NameSpace(17)
  foreach ($seg in $chain) {
    if (-not $cur) { return $null }
    $match = $null
    foreach ($it in $cur.Items()) {
      if ($it.Name -eq $seg -and $it.IsFolder) { $match = $it; break }
    }
    if (-not $match) { return $null }
    $cur = $match.GetFolder
  }
  return $cur
}
"""


def list_mtp_targets() -> list[dict]:
    """List connected Windows MTP portable devices and their storage chains (e.g. S25+ -> Armazenamento interno)."""
    if os.name != 'nt':
        return []
    ps = r"""
$sh = New-Object -ComObject Shell.Application
$ns = $sh.NameSpace(17)
$out = @()
if ($ns) {
  foreach ($dev in $ns.Items()) {
    $p = [string]$dev.Path
    if ($p -like '::*' -or $p -like '*usb#*') {
      $f = $dev.GetFolder
      if ($f) {
        $stors = @($f.Items())
        if ($stors.Count -gt 0) {
          foreach ($s in $stors) {
            if ($s.IsFolder) {
              $out += [pscustomobject]@{
                device = [string]$dev.Name
                storage = [string]$s.Name
                label = "$($dev.Name) — $($s.Name)"
                chain = @([string]$dev.Name, [string]$s.Name)
              }
            }
          }
        } else {
          $out += [pscustomobject]@{
            device = [string]$dev.Name
            storage = ''
            label = [string]$dev.Name
            chain = @([string]$dev.Name)
          }
        }
      }
    }
  }
}
ConvertTo-Json -InputObject @($out) -Compress
"""
    data = _run_powershell_sta_json(ps, timeout=20)
    if not data:
        return []
    if isinstance(data, dict):
        return [data]
    return [d for d in data if isinstance(d, dict) and d.get('chain')]


def list_mtp_subfolders(chain: list[str]) -> list[dict]:
    """Return immediate subfolders inside a Windows MTP device path chain."""
    if os.name != 'nt' or not chain:
        return []
    ps_items = ', '.join(json.dumps(str(s), ensure_ascii=False) for s in chain)
    ps = _MTP_RESOLVE_PS + f"""
[string[]]$chain = @({ps_items})
$cur = Resolve-MtpFolder $chain
$out = @()
if ($cur) {{
  foreach ($it in $cur.Items()) {{
    if ($it.IsFolder -and -not $it.Name.StartsWith('.')) {{
      $out += [pscustomobject]@{{ name = [string]$it.Name; chain = @($chain) + @([string]$it.Name) }}
    }}
  }}
}}
$out = $out | Sort-Object name
ConvertTo-Json -InputObject @($out) -Compress
"""
    data = _run_powershell_sta_json(ps, timeout=20)
    if not data:
        return []
    if isinstance(data, dict):
        return [data]
    return [d for d in data if isinstance(d, dict) and d.get('chain')]


def copy_files_to_mtp(files: list[Path], dest_chain: list[str], subfolder_name: str = '') -> tuple[int, int]:
    """Copy audio files to a Windows MTP phone/device folder chain via Shell COM without duplicates."""
    if os.name != 'nt':
        raise RuntimeError('Cópia MTP direta disponível apenas no Windows.')
    valid = [p for p in files if p.is_file() and p.suffix.lower() in (AUDIO_EXTS | {'.m3u8', '.m3u'})]
    if not valid:
        return 0, 0
    stage_dir = Path(tempfile.mkdtemp(prefix='mlm_mtp_stage_'))
    try:
        staged_names: list[str] = []
        for p in valid:
            dst_f = stage_dir / p.name
            if not dst_f.exists():
                try:
                    os.link(p, dst_f)
                except OSError:
                    shutil.copy2(p, dst_f)
                staged_names.append(p.name)

        ps_items = ', '.join(json.dumps(str(s), ensure_ascii=False) for s in dest_chain)
        sub_json = json.dumps((subfolder_name or '').strip(), ensure_ascii=False)
        stage_json = json.dumps(str(stage_dir), ensure_ascii=False)
        ps = _MTP_RESOLVE_PS + f"""
$sh = New-Object -ComObject Shell.Application
[string[]]$chain = @({ps_items})
$subName = {sub_json}
$stagePath = {stage_json}
$dest = Resolve-MtpFolder $chain
if (-not $dest) {{ throw "Dispositivo MTP não acessível. Desbloqueie o celular e deixe em Transferência de arquivos (MTP)." }}
if ($subName -ne '') {{
  $existingSub = $null
  foreach ($it in $dest.Items()) {{
    if ($it.IsFolder -and $it.Name -eq $subName) {{ $existingSub = $it; break }}
  }}
  if (-not $existingSub) {{
    $dest.NewFolder($subName)
    for ($w = 0; $w -lt 25 -and -not $existingSub; $w++) {{
      Start-Sleep -Milliseconds 150
      foreach ($it in $dest.Items()) {{
        if ($it.IsFolder -and $it.Name -eq $subName) {{ $existingSub = $it; break }}
      }}
    }}
  }}
  if (-not $existingSub) {{ throw "Não foi possível criar/abrir subpasta '$subName' no dispositivo." }}
  $dest = $existingSub.GetFolder
}}
$existing = @{{}}
foreach ($it in $dest.Items()) {{
  if (-not $it.IsFolder) {{ $existing[$it.Name.ToLowerInvariant()] = $true }}
}}
$srcNs = $sh.NameSpace($stagePath)
$copied = 0
$skipped = 0
$toCopy = @()
foreach ($it in $srcNs.Items()) {{
  $k = $it.Name.ToLowerInvariant()
  $base = [System.IO.Path]::GetFileNameWithoutExtension($it.Name).ToLowerInvariant()
  if ($existing.ContainsKey($k) -or $existing.ContainsKey($base)) {{
    $skipped++
  }} else {{
    $toCopy += $it
  }}
}}
foreach ($it in $toCopy) {{
  # 0x0614 = FOF_SILENT | FOF_NOCONFIRMATION | FOF_NOCONFIRMMKDIR | FOF_NOERRORUI
  $dest.CopyHere($it, 0x0614)
  $copied++
}}
if ($copied -gt 0) {{
  $expected = $existing.Count + $copied
  for ($w = 0; $w -lt 80; $w++) {{
    $curCount = (@($dest.Items() | Where-Object {{ -not $_.IsFolder }})).Count
    if ($curCount -ge $expected) {{ break }}
    Start-Sleep -Milliseconds 300
  }}
}}
[pscustomobject]@{{ copied = $copied; skipped = $skipped }} | ConvertTo-Json -Compress
"""
        res = _run_powershell_sta_json(ps, timeout=max(120, len(staged_names) * 4))
        if isinstance(res, dict):
            return int(res.get('copied') or 0), int(res.get('skipped') or 0)
        return 0, 0
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def fetch_tidal_user_playlists(tidal_token: str, user_id: str, country_code: str = 'BR', limit: int = 30) -> list[dict]:
    """Fetch the signed-in user's TIDAL playlists."""
    if not tidal_token or not user_id:
        return []
    cc = (country_code or 'BR').strip().upper()
    sess = _get_pooled_session()
    r = sess.get(
        f'https://api.tidal.com/v1/users/{user_id}/playlists?countryCode={cc}&limit={int(limit)}',
        headers={'Authorization': f'Bearer {tidal_token}', 'Accept': 'application/json'},
        timeout=10,
    )
    if r.status_code != 200:
        return []
    items = (r.json() or {}).get('items') or []
    out: list[dict] = []
    for pl in items:
        uid = str(pl.get('uuid') or '')
        if not uid:
            continue
        sq = str(pl.get('squareImage') or pl.get('image') or '')
        cov_url = f'https://resources.tidal.com/images/{sq.replace("-", "/")}/320x320.jpg' if sq else ''
        out.append({
            'uuid': uid,
            'title': str(pl.get('title') or 'Playlist TIDAL'),
            'tracks_count': int(pl.get('numberOfTracks') or 0),
            'url': f'https://tidal.com/playlist/{uid}',
            'cover_url': cov_url,
        })
    return out


def _track_dedupe_keys(artist: str, title: str) -> set[tuple[str, str]]:
    """Produce exact and base normalized keys to guarantee zero duplicate song recommendations."""
    a_full = norm(artist or '')
    a_prim = norm(re.split(r',|&|\b(?:feat|ft)\.?\b', artist or '', flags=re.I)[0])
    t_full = norm(title or '')
    t_base = norm(_strip_chained_suffixes(title or ''))
    t_core = norm(re.split(r'\s+-\s+', _strip_chained_suffixes(title or ''), maxsplit=1)[0])
    keys: set[tuple[str, str]] = set()
    for a in (a_full, a_prim):
        if not a:
            continue
        for t in (t_full, t_base, t_core):
            if t:
                keys.add((a, t))
    if not keys and t_core:
        keys.add(('', t_core))
    return keys


def fetch_similar_tracks_for_seeds(seed_tracks: list[dict], tidal_token: str, country_code: str = 'BR',
                                   limit: int = 20, extra_exclude_tracks: list[dict] | None = None) -> list[dict]:
    """Return strictly non-duplicate curated tracks/artists using TIDAL radio for all seeds & local library."""
    if not tidal_token or not seed_tracks:
        return []
    cc = (country_code or 'BR').strip().upper()
    existing_keys: set[tuple[str, str]] = set()
    existing_ids: set[str] = set()
    all_known = list(seed_tracks) + list(extra_exclude_tracks or [])
    for t in all_known:
        existing_keys.update(_track_dedupe_keys(str(t.get('artist') or ''), str(t.get('title') or '')))
        u = str(t.get('url') or '')
        if 'tidal.com/track/' in u:
            tid = u.rstrip('/').split('/')[-1].split('?')[0]
            if tid.isdigit():
                existing_ids.add(tid)
        if t.get('id') and str(t.get('id')).isdigit():
            existing_ids.add(str(t['id']))

    tidal_all = [
        str(t.get('url', '')).rstrip('/').split('/')[-1].split('?')[0]
        for t in seed_tracks if 'tidal.com/track/' in str(t.get('url', ''))
    ]
    tidal_all = [x for x in tidal_all if x.isdigit()]
    seed_ids: list[str] = []
    if tidal_all:
        step = max(1, len(tidal_all) // 5)
        seed_ids = [tidal_all[i] for i in range(0, len(tidal_all), step)][:5]
    else:
        step = max(1, len(seed_tracks) // 4)
        for t in [seed_tracks[i] for i in range(0, len(seed_tracks), step)][:4]:
            q = f"{t.get('artist', '')} {t.get('title', '')}".strip()
            if not q:
                continue
            try:
                items = _fast_v1_track_search(q, tidal_token, country_code=cc, limit=8)
                ranked = rank_tidal_candidates(items, str(t.get('title') or ''), str(t.get('artist') or ''), duration_s=int(t.get('duration_s') or 0))
                chosen_list = ranked if ranked else items
                if chosen_list and chosen_list[0].get('id'):
                    tid = str(chosen_list[0]['id'])
                    existing_ids.add(tid)
                    seed_ids.append(tid)
            except Exception:
                continue

    if not seed_ids:
        return []

    def load_radio(tid: str) -> list[dict]:
        sess = _get_pooled_session()
        hdrs = {'Authorization': f'Bearer {tidal_token}', 'Accept': 'application/json'}
        try:
            r = sess.get(f'https://api.tidal.com/v1/tracks/{tid}/radio?countryCode={cc}&limit=25', headers=hdrs, timeout=5)
            if r.status_code == 200:
                items = list((r.json() or {}).get('items') or [])
                if items:
                    return items
            # Fallback para faixas indie sem radio: buscar top faixas de artistas semelhantes + mesmo artista
            rt = sess.get(f'https://api.tidal.com/v1/tracks/{tid}?countryCode={cc}', headers=hdrs, timeout=5)
            if rt.status_code == 200:
                aid = ((rt.json() or {}).get("artist") or {}).get("id")
                if aid:
                    out_fb = []
                    rs = sess.get(f'https://api.tidal.com/v1/artists/{aid}/similar?countryCode={cc}&limit=6', headers=hdrs, timeout=5)
                    sim_artists = [a.get('id') for a in ((rs.json() or {}).get('items') or []) if a.get('id')] if rs.status_code == 200 else []
                    for target_aid in ([aid] + sim_artists[:4]):
                        rtop = sess.get(f'https://api.tidal.com/v1/artists/{target_aid}/toptracks?countryCode={cc}&limit=8', headers=hdrs, timeout=5)
                        if rtop.status_code == 200:
                            out_fb.extend((rtop.json() or {}).get('items') or [])
                    return out_fb
        except Exception:
            pass
        return []

    with ThreadPoolExecutor(max_workers=min(5, len(seed_ids))) as pool:
        pages = list(pool.map(load_radio, seed_ids))

    suggestions: list[dict] = []
    seen_out: set[str] = set()
    for page in pages:
        for tr in page:
            tid = str(tr.get('id') or '')
            if not tid or tid in existing_ids or tid in seen_out:
                continue
            title_s = str(tr.get('title') or '').strip()
            art_s = str((tr.get('artist') or {}).get('name') or '').strip()
            if not art_s and tr.get('artists'):
                art_s = str((tr['artists'][0] or {}).get('name') or '').strip()
            t_keys = _track_dedupe_keys(art_s, title_s)
            if not title_s or (t_keys & existing_keys):
                continue
            seen_out.add(tid)
            existing_keys.update(t_keys)
            alb = tr.get('album') or {}
            cov_id = str(alb.get('cover') or '')
            suggestions.append({
                'id': tid,
                'title': title_s,
                'artist': art_s,
                'album': str(alb.get('title') or ''),
                'duration_s': int(tr.get('duration') or 0),
                'quality': str(tr.get('audioQuality') or 'LOSSLESS'),
                'url': f'https://tidal.com/track/{tid}',
                'cover_url': f'https://resources.tidal.com/images/{cov_id.replace("-", "/")}/160x160.jpg' if cov_id else '',
            })
            if len(suggestions) >= limit:
                return suggestions
    return suggestions


def _tidal_img_url(uuid_str: str, size: int = 320) -> str:
    s = (uuid_str or '').strip()
    return f'https://resources.tidal.com/images/{s.replace("-", "/")}/{size}x{size}.jpg' if s else ''


def fetch_tidal_page_feed(page_path: str, tidal_token: str, country_code: str = 'BR') -> dict:
    """Fetch official TIDAL Desktop page feeds (home, explore, genre_dance_electronic, genre_indierock, etc.)."""
    if not tidal_token:
        return {'title': '', 'playlists': [], 'mixes': [], 'tracks': [], 'albums': []}
    cc = (country_code or 'BR').strip().upper()
    clean_p = (page_path or 'pages/home').lstrip('/')
    url = f'https://api.tidal.com/v1/{clean_p}?countryCode={cc}&deviceType=DESKTOP&locale=pt_BR'
    r = _get_pooled_session().get(url, headers={'Authorization': f'Bearer {tidal_token}', 'Accept': 'application/json'}, timeout=10)
    if r.status_code != 200:
        return {'title': clean_p, 'playlists': [], 'mixes': [], 'tracks': [], 'albums': []}
    data = r.json() or {}
    playlists, mixes, tracks, albums = [], [], [], []
    seen_p, seen_m, seen_t, seen_a = set(), set(), set(), set()
    for row in data.get('rows') or []:
        for mod in row.get('modules') or []:
            m_title = str(mod.get('title') or '')
            items = ((mod.get('pagedList') or {}).get('items')) or []
            m_type = str(mod.get('type') or '')
            for it in items:
                if m_type == 'PLAYLIST_LIST' or it.get('uuid'):
                    uid = str(it.get('uuid') or '')
                    if uid and uid not in seen_p:
                        seen_p.add(uid)
                        playlists.append({
                            'uuid': uid,
                            'title': str(it.get('title') or 'Playlist TIDAL'),
                            'subtitle': m_title or str(it.get('description') or ''),
                            'tracks_count': int(it.get('numberOfTracks') or 0),
                            'url': f'https://tidal.com/playlist/{uid}',
                            'cover_url': _tidal_img_url(it.get('squareImage') or it.get('image') or '', 320),
                        })
                elif m_type == 'MIX_LIST' or (it.get('id') and 'mix' in str(it.get('mixType') or m_title).lower()):
                    mid = str(it.get('id') or '')
                    if mid and mid not in seen_m:
                        seen_m.add(mid)
                        imgs = it.get('images') or {}
                        cov = (imgs.get('SMALL') or imgs.get('MEDIUM') or {}).get('url') or ''
                        mixes.append({
                            'id': mid,
                            'title': str(it.get('title') or 'My Mix'),
                            'subtitle': str(it.get('subTitle') or m_title),
                            'url': f'https://tidal.com/mix/{mid}',
                            'cover_url': cov,
                        })
                elif m_type == 'TRACK_LIST':
                    tid = str(it.get('id') or '')
                    if tid and tid not in seen_t:
                        seen_t.add(tid)
                        art_s = str((it.get('artist') or {}).get('name') or '')
                        if not art_s and it.get('artists'):
                            art_s = str((it['artists'][0] or {}).get('name') or '')
                        alb = it.get('album') or {}
                        tracks.append({
                            'id': tid,
                            'title': str(it.get('title') or ''),
                            'artist': art_s,
                            'album': str(alb.get('title') or ''),
                            'duration_s': int(it.get('duration') or 0),
                            'quality': str(it.get('audioQuality') or 'LOSSLESS'),
                            'url': f'https://tidal.com/track/{tid}',
                            'cover_url': _tidal_img_url(alb.get('cover') or '', 160),
                        })
                elif m_type == 'ALBUM_LIST':
                    aid = str(it.get('id') or '')
                    if aid and aid not in seen_a:
                        seen_a.add(aid)
                        art_s = str((it.get('artist') or {}).get('name') or '')
                        if not art_s and it.get('artists'):
                            art_s = str((it['artists'][0] or {}).get('name') or '')
                        albums.append({
                            'id': aid,
                            'title': str(it.get('title') or ''),
                            'artist': art_s,
                            'url': f'https://tidal.com/album/{aid}',
                            'cover_url': _tidal_img_url(it.get('cover') or '', 320),
                        })
    return {
        'title': str(data.get('title') or clean_p),
        'playlists': playlists,
        'mixes': mixes,
        'tracks': tracks,
        'albums': albums,
    }


def fetch_curated_discovery_playlist(category: str, tidal_token: str, country_code: str = 'BR',
                                     exclude_tracks: list[dict] | None = None, limit: int = 35) -> dict:
    """Build a fresh, deduplicated TIDAL FLAC playlist by genre, global hits, new releases, or local seeds."""
    if not tidal_token:
        raise ValueError('Conecte o Token TIDAL primeiro para gerar playlists com curadoria.')
    cc = (country_code or 'BR').strip().upper()
    existing_keys: set[tuple[str, str]] = set()
    existing_ids: set[str] = set()
    for t in (exclude_tracks or []):
        existing_keys.update(_track_dedupe_keys(str(t.get('artist') or ''), str(t.get('title') or '')))
        u = str(t.get('url') or '')
        if 'tidal.com/track/' in u:
            existing_ids.add(u.rstrip('/').split('/')[-1].split('?')[0])

    cat_map = {
        'eletronica': ('Eletrônica • Mais Ouvidas & Lançamentos', 'pages/genre_dance_electronic', 106),
        'rock_indie': ('Rock & Indie • Melhores Atuais & Mundo', 'pages/genre_indierock', 152),
        'mpb_brasil': ('MPB & Brasil • Destaques & Novidades', 'pages/genre_local', 0),
        'lancamentos': ('Lançamentos da Semana (TIDAL New)', 'pages/explore_new_music', 0),
        'top_mundo': ('Top Mundo • Mais Ouvidas Agora', 'pages/explore_top_music', 0),
        'hires': ('Hi-Res 24-bit Master • Curadoria TIDAL', 'pages/hires', 0),
    }
    label, tidal_page, deezer_genre = cat_map.get(category, ('Mix TIDAL Personalizado', 'pages/home', 0))
    raw_candidates: list[dict] = []

    if category == 'gosto_pessoal' and exclude_tracks:
        sugg = fetch_similar_tracks_for_seeds(exclude_tracks, tidal_token, cc, limit=limit, extra_exclude_tracks=exclude_tracks)
        return {'title': 'Para Você • Artistas Parecidos (Zero Repetidas)', 'source': 'TIDAL', 'tracks': sugg, 'playlists': [], 'mixes': [], 'filtered_out': 0}

    feed = fetch_tidal_page_feed(tidal_page, tidal_token, cc)
    raw_candidates.extend(feed.get('tracks') or [])
    # Expand top 2 official TIDAL editorial playlists in that category
    for pl in (feed.get('playlists') or [])[:2]:
        try:
            prev = fetch_playlist_preview(pl['url'], tidal_token=tidal_token, country_code=cc)
            raw_candidates.extend((prev.get('tracks') or [])[:20])
        except Exception:
            pass
    if not raw_candidates and feed.get('mixes'):
        try:
            mp = fetch_playlist_preview(feed['mixes'][0]['url'], tidal_token=tidal_token, country_code=cc)
            raw_candidates.extend(mp.get('tracks') or [])
        except Exception:
            pass

    # Enrich with global chart tracks matched to TIDAL FLAC (gives fresh current global hits!)
    if deezer_genre or category in ('top_mundo', 'eletronica', 'rock_indie'):
        try:
            r_dz = _get_pooled_session().get(f'https://api.deezer.com/chart/{deezer_genre}/tracks?limit=20', timeout=6)
            if r_dz.status_code == 200:
                dz_items = [
                    {
                        'title': str(x.get('title') or ''),
                        'artist': str((x.get('artist') or {}).get('name') or ''),
                        'duration_s': int(x.get('duration') or 0),
                        'url': '',
                    }
                    for x in ((r_dz.json() or {}).get('data') or [])
                ]
                matched, _ = match_tracks_to_tidal_flac(dz_items[:15], tidal_token, cc)
                raw_candidates.extend([m for m in matched if m.get('matched_tidal')])
        except Exception:
            pass

    final_tracks: list[dict] = []
    filtered_out = 0
    for idx, tr in enumerate(raw_candidates, start=1):
        u = str(tr.get('url') or '')
        tid = u.rstrip('/').split('/')[-1].split('?')[0] if 'tidal.com/track/' in u else str(tr.get('id') or '')
        if not tid or tid in existing_ids:
            if tid and tid in existing_ids:
                filtered_out += 1
            continue
        title_s = str(tr.get('title') or '').strip()
        art_s = str(tr.get('artist') or '').strip()
        keys = _track_dedupe_keys(art_s, title_s)
        if not title_s or (keys & existing_keys):
            if title_s and (keys & existing_keys):
                filtered_out += 1
            continue
        existing_ids.add(tid)
        existing_keys.update(keys)
        final_tracks.append({
            'index': len(final_tracks) + 1,
            'id': tid,
            'title': title_s,
            'artist': art_s,
            'album': str(tr.get('album') or ''),
            'duration_s': int(tr.get('duration_s') or 0),
            'quality': str(tr.get('quality') or 'LOSSLESS'),
            'url': f'https://tidal.com/track/{tid}',
            'cover_url': str(tr.get('cover_url') or ''),
        })
        if len(final_tracks) >= limit:
            break
    return {
        'title': label,
        'source': 'TIDAL',
        'tracks': final_tracks,
        'playlists': list(feed.get('playlists') or []),
        'mixes': list(feed.get('mixes') or []),
        'filtered_out': filtered_out,
    }


def write_poweramp_m3u8(files: list[Path], playlist_name: str, dest_dir: Path) -> Path:
    """Write a Poweramp-friendly UTF-8 .m3u8 playlist referencing relative audio files."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r'[\\/:*?"<>|]+', '', (playlist_name or 'Playlist').strip()) or 'Playlist'
    out = dest_dir / f'{safe}.m3u8'
    lines = ['#EXTM3U', f'#PLAYLIST:{safe}']
    for p in files:
        if not p.is_file() or p.suffix.lower() not in AUDIO_EXTS:
            continue
        try:
            rel = p.relative_to(dest_dir).as_posix()
        except ValueError:
            rel = p.name
        lines.append(f'#EXTINF:-1,{p.stem}')
        lines.append(rel)
    out.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return out


EQ_PRESETS: dict[str, tuple[str, str]] = {
    'flat': ('Flat (Bit-Perfect)', ''),
    'bass': ('Bass & Sub (+6 dB)', 'equalizer=f=60:t=q:w=1.2:g=6,equalizer=f=120:t=q:w=1.2:g=4,equalizer=f=12000:t=q:w=1.2:g=2'),
    'eletronica': ('Eletrônica / Club', 'equalizer=f=55:t=q:w=1.2:g=5,equalizer=f=250:t=q:w=1.2:g=-2,equalizer=f=4000:t=q:w=1.2:g=3,equalizer=f=14000:t=q:w=1.2:g=5'),
    'rock': ('Rock / Indie', 'equalizer=f=80:t=q:w=1.2:g=4,equalizer=f=1000:t=q:w=1.2:g=-1.5,equalizer=f=3500:t=q:w=1.2:g=3.5,equalizer=f=10000:t=q:w=1.2:g=4'),
    'vocal': ('Vocal / Clareza', 'equalizer=f=120:t=q:w=1.2:g=-2,equalizer=f=1800:t=q:w=1.2:g=4,equalizer=f=5000:t=q:w=1.2:g=3'),
}


def render_ffmpeg_eq_temp(src: Path, preset_key: str, cache_dir: Path, ffmpeg_bin: str | None,
                          af_override: str | None = None) -> Path:
    """Apply Poweramp-inspired acoustic EQ preset cleanly as fast PCM WAV into cache_dir; returns src on flat/error.

    af_override: cadeia de filtros própria (EQ de 5 bandas / tom), usada no lugar do preset.
    """
    key = (preset_key or 'flat').lower()
    if af_override is None and (key == 'flat' or key not in EQ_PRESETS):
        return src
    if not ffmpeg_bin or not src.is_file():
        return src
    af_str = af_override if af_override is not None else EQ_PRESETS[key][1]
    if not af_str:
        return src
    t0 = time.perf_counter()
    cache_dir.mkdir(parents=True, exist_ok=True)
    import hashlib
    stat = src.stat()
    tag = hashlib.sha256(f'{src}|{stat.st_size}|{int(stat.st_mtime)}|{key}|{af_str}|wav24'.encode('utf-8', 'replace')).hexdigest()[:16]
    out = cache_dir / f'eq_{key}_{tag}.wav'
    if out.is_file() and out.stat().st_size > 0:
        log_perf('EQ_RENDER', preset=key, cached=1, ms=int((time.perf_counter() - t0) * 1000))
        return out
    tmp_out = cache_dir / f'.tmp_{os.getpid()}_{threading.get_ident()}_{tag}.wav'
    cmd = [
        ffmpeg_bin, '-y', '-v', 'error', '-threads', '2',
        '-i', str(src), '-vn', '-af', af_str, '-c:a', 'pcm_s24le', str(tmp_out),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, creationflags=NO_WINDOW)
        if res.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
            tmp_out.replace(out)
            log_perf('EQ_RENDER', preset=key, cached=0, ms=int((time.perf_counter() - t0) * 1000))
            return out
    except Exception:
        pass
    finally:
        try:
            if tmp_out.exists():
                tmp_out.unlink()
        except OSError:
            pass
    log_perf('EQ_RENDER', preset=key, cached=0, ok=0, ms=int((time.perf_counter() - t0) * 1000))
    return src


def fetch_tidal_track_credits(track_id: str | int, tidal_token: str, country_code: str = 'BR', timeout: int = 8) -> dict:
    """Fetch track contributors/credits and release details from TIDAL API."""
    cc = (country_code or 'BR').strip().upper()
    tid = str(track_id).strip()
    if not tid or not tidal_token:
        return {}
    sess = _get_pooled_session()
    headers = {'Authorization': f'Bearer {tidal_token}', 'Accept': 'application/json'}
    info: dict = {'id': tid, 'credits': []}
    try:
        r_tr = sess.get(f'https://api.tidal.com/v1/tracks/{tid}?countryCode={cc}', headers=headers, timeout=timeout)
        if r_tr.status_code == 200:
            jd = r_tr.json() or {}
            alb = jd.get('album') or {}
            art = jd.get('artist') or ((jd.get('artists') or [{}])[0] if jd.get('artists') else {})
            info.update({
                'title': str(jd.get('title') or ''),
                'artist': ', '.join(str(a.get('name') or '') for a in (jd.get('artists') or []) if a.get('name')) or str(art.get('name') or ''),
                'album': str(alb.get('title') or ''),
                'release_date': str(alb.get('releaseDate') or jd.get('streamStartDate') or '')[:10],
                'isrc': str(jd.get('isrc') or ''),
                'copyright': str(jd.get('copyright') or ''),
                'duration_s': int(jd.get('duration') or 0),
                'audio_quality': str(jd.get('audioQuality') or ''),
            })
    except Exception:
        pass
    try:
        r_cr = sess.get(f'https://api.tidal.com/v1/tracks/{tid}/credits?countryCode={cc}', headers=headers, timeout=timeout)
        if r_cr.status_code == 200:
            items = r_cr.json()
            if isinstance(items, dict):
                items = items.get('items') or []
            parsed_credits: list[tuple[str, list[str]]] = []
            for row in items or []:
                role = str(row.get('type') or '').strip()
                names = [str(c.get('name') or '').strip() for c in (row.get('contributors') or []) if c.get('name')]
                if role and names:
                    parsed_credits.append((role, names))
            info['credits'] = parsed_credits
    except Exception:
        pass
    return info


def extract_local_track_credits(filepath: Path) -> dict:
    """Extract embedded metadata and audio stream properties from a local track file."""
    info: dict = {'title': filepath.stem, 'artist': '', 'album': '', 'release_date': '', 'isrc': '', 'copyright': '', 'credits': []}
    try:
        from mutagen import File as _MFile
        easy = _MFile(filepath, easy=True)
        if easy:
            for dst, key in (('title', 'title'), ('artist', 'artist'), ('album', 'album'), ('release_date', 'date'), ('isrc', 'isrc'), ('copyright', 'copyright')):
                v = easy.get(key)
                if v:
                    info[dst] = str(v[0])
            creds: list[tuple[str, list[str]]] = []
            for role, key in (('Artista', 'artist'), ('Artista do Álbum', 'albumartist'), ('Compositor', 'composer'), ('Gênero', 'genre'), ('Gravadora', 'organization')):
                v = easy.get(key)
                if v:
                    creds.append((role, [str(x) for x in v if x]))
            info['credits'] = creds
        raw = _MFile(filepath)
        if raw and getattr(raw, 'info', None):
            sr = getattr(raw.info, 'sample_rate', 0)
            bps = getattr(raw.info, 'bits_per_sample', 0)
            if sr and bps:
                info['audio_quality'] = f'{bps}-bit / {sr / 1000:.1f} kHz'
            elif sr:
                info['audio_quality'] = f'{sr / 1000:.1f} kHz'
    except Exception:
        pass
    return info


def _fast_v1_track_search(query: str, tidal_token: str, country_code: str = "BR", limit: int = 5) -> list[dict]:
    """Fast v1 track search that never blocks on v2 cooldown locks."""
    q_clean = (query or "").strip()
    if not q_clean or not tidal_token:
        return []
    cc = (country_code or "BR").strip().upper()
    try:
        r = _get_pooled_session().get(
            f"https://api.tidal.com/v1/search/tracks?query={quote(q_clean)}&limit={int(limit)}&countryCode={cc}",
            headers={"Authorization": f"Bearer {tidal_token}", "Accept": "application/json"},
            timeout=5,
        )
        if r.status_code == 200:
            return list((r.json() or {}).get("items") or [])
    except Exception:
        pass
    return []


def fetch_lyrics_online(title: str, artist: str, track_id: str = "", tidal_token: str = "", country_code: str = "BR",
                        duration_s: int = 0) -> str:
    """Fetch synced or plain lyrics from TIDAL v1 first (zero cooldown sleep), falling back to LRCLIB."""
    cc = (country_code or "BR").strip().upper()
    tid = str(track_id or "").strip()
    sess = _get_pooled_session()
    clean_title = _strip_chained_suffixes(title or "").strip() or (title or "").strip()
    clean_artist = re.split(r",|&|\b(?:feat|ft)\.?\b", artist or "", flags=re.I)[0].strip() or (artist or "").strip()
    if tidal_token:
        if not tid and clean_title:
            items = _fast_v1_track_search(f"{clean_artist} {clean_title}".strip(), tidal_token, cc, limit=5)
            ranked = rank_tidal_candidates(items, clean_title, clean_artist)
            if ranked and ranked[0].get("id"):
                tid = str(ranked[0]["id"])
            elif items and items[0].get("id"):
                tid = str(items[0]["id"])
        if tid:
            try:
                r = sess.get(
                    f"https://api.tidal.com/v1/tracks/{tid}/lyrics?countryCode={cc}",
                    headers={"Authorization": f"Bearer {tidal_token}", "Accept": "application/json"},
                    timeout=5,
                )
                if r.status_code == 200:
                    jd = r.json() or {}
                    lyr = str(jd.get("subtitles") or jd.get("lyrics") or "").strip()
                    if lyr:
                        return lyr
            except Exception:
                pass
    # Fallback to LRCLIB (worldwide open synced LRC database - covers indie tracks missing on TIDAL)
    if clean_title:
        for url_lrc in (
            f"https://lrclib.net/api/get?artist_name={quote(clean_artist)}&track_name={quote(clean_title)}",
            f"https://lrclib.net/api/search?track_name={quote(clean_title)}&artist_name={quote(clean_artist)}",
            f"https://lrclib.net/api/search?q={quote(f'{clean_artist} {clean_title}'.strip())}",
        ):
            try:
                rl = sess.get(url_lrc, headers={"User-Agent": "ZeroMusic/1.0"}, timeout=5)
                if rl.status_code != 200:
                    continue
                data = rl.json()
                rows = [data] if isinstance(data, dict) else (data if isinstance(data, list) else [])
                from library_tools import pick_best_lrclib_lyrics
                txt = pick_best_lrclib_lyrics(rows[:10], clean_title, clean_artist, int(duration_s or 0))
                if txt:
                    return txt
            except Exception:
                continue
    return ""
