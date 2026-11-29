"""Audio analysis, ReplayGain, LRC extraction, compact export, playlist preview, and ISRC matching."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

import numpy as np
import soundfile as sf

from flac_matcher import export_spotify_playlist, norm
from playlist_api import identify_media_url

AUDIO_EXTS = frozenset({'.flac', '.m4a', '.opus', '.mp3', '.ogg', '.wav'})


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
    """Transcode selected audio files into a compact mobile-ready folder keeping tags and cover."""
    if not ffmpeg_bin:
        raise ValueError('FFmpeg não encontrado para conversão compacta.')
    dest_dir.mkdir(parents=True, exist_ok=True)
    ext = '.opus' if codec == 'opus' else '.m4a'
    enc = 'libopus' if codec == 'opus' else 'aac'
    created: list[Path] = []
    for src in files:
        if not src.is_file() or src.suffix.lower() not in AUDIO_EXTS:
            continue
        out = dest_dir / f'{src.stem}{ext}'
        if out.exists() and out.stat().st_size > 0:
            created.append(out)
            continue
        cmd = [
            ffmpeg_bin, '-y', '-v', 'error', '-i', str(src),
            '-map', '0:a', '-map', '0:v?',
            '-c:a', enc, '-b:a', bitrate,
            '-c:v', 'copy',
            '-map_metadata', '0',
            str(out),
        ]
        res = subprocess.run(cmd, capture_output=True, creationflags=NO_WINDOW)
        if res.returncode != 0 or not out.is_file():
            # Fallback audio-only without video/cover stream if container rejects copy
            cmd_fb = [ffmpeg_bin, '-y', '-v', 'error', '-i', str(src), '-vn', '-c:a', enc, '-b:a', bitrate, '-map_metadata', '0', str(out)]
            subprocess.run(cmd_fb, capture_output=True, creationflags=NO_WINDOW)
        if out.is_file() and out.stat().st_size > 0:
            created.append(out)
    return created


def _tidal_get_json(path_and_query: str, token: str, timeout: int = 12) -> dict:
    req = Request(
        f'https://api.tidal.com/v1/{path_and_query.lstrip("/")}',
        headers={'Authorization': f'Bearer {token}', 'Accept': 'application/json', 'User-Agent': 'MusicLibraryManager/0.7'},
        method='GET',
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8', 'replace'))
    except HTTPError as exc:
        raise ValueError(f'TIDAL API HTTP {exc.code}') from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ValueError(f'Falha de conexão com TIDAL: {exc}') from exc


def _fetch_spotify_embed_preview(url: str, timeout: int = 12) -> dict | None:
    """Fast, zero-CMD, login-free Spotify playlist/album/track parser via Spotify embed JSON."""
    parts = urlsplit(url.strip())
    segs = [s for s in parts.path.split('/') if s]
    if segs and segs[0].lower().startswith('intl-'):
        segs = segs[1:]
    if len(segs) < 2 or segs[0].lower() not in ('playlist', 'album', 'track'):
        return None
    kind, res_id = segs[0].lower(), segs[1]
    emb_url = f'https://open.spotify.com/embed/{kind}/{res_id}'
    req = Request(emb_url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}, method='GET')
    try:
        with urlopen(req, timeout=timeout) as resp:
            html = resp.read().decode('utf-8', 'replace')
    except Exception:
        return None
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
        if kind == 'playlist':
            meta = _tidal_get_json(f'playlists/{res_id}?countryCode={cc}', tidal_token)
            title = str(meta.get('title') or title)
            offset = 0
            while offset < 10000:
                page = _tidal_get_json(f'playlists/{res_id}/items?countryCode={cc}&limit=100&offset={offset}', tidal_token)
                items = page.get('items') or []
                for idx, entry in enumerate(items, start=offset + 1):
                    t = entry.get('item') or entry
                    if not t.get('id'):
                        continue
                    tracks.append({
                        'index': idx,
                        'title': str(t.get('title') or ''),
                        'artist': str((t.get('artist') or {}).get('name') or ''),
                        'album': str((t.get('album') or {}).get('title') or ''),
                        'duration_s': int(t.get('duration') or 0),
                        'isrc': str(t.get('isrc') or ''),
                        'quality': str(t.get('audioQuality') or ''),
                        'url': f'https://tidal.com/track/{t["id"]}',
                    })
                if len(items) < 100:
                    break
                offset += 100
        elif kind == 'album':
            meta = _tidal_get_json(f'albums/{res_id}?countryCode={cc}', tidal_token)
            title = str(meta.get('title') or title)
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
                })
        elif kind == 'track':
            t = _tidal_get_json(f'tracks/{res_id}?countryCode={cc}', tidal_token)
            title = str(t.get('title') or title)
            tracks.append({
                'index': 1,
                'title': title,
                'artist': str((t.get('artist') or {}).get('name') or ''),
                'album': str((t.get('album') or {}).get('title') or ''),
                'duration_s': int(t.get('duration') or 0),
                'isrc': str(t.get('isrc') or ''),
                'quality': str(t.get('audioQuality') or ''),
                'url': f'https://tidal.com/track/{t["id"]}',
            })
        return {'title': title, 'source': 'TIDAL', 'tracks': tracks}

    if svc == 'Spotify':
        fast = _fetch_spotify_embed_preview(ident)
        # Embed caps playlists at 100 tracks; if playlist hits 100 tracks and spotdl is available, try full fetch (25s timeout).
        if fast and fast.get('tracks') and len(fast['tracks']) < 100:
            return fast
        if spotdl_bin:
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    meta_file = Path(tmp) / 'meta.spotdl'
                    songs = export_spotify_playlist(ident, spotdl_bin, meta_file, timeout=25)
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
                        return {'title': f'{(fast or {}).get("title") or "Spotify"} ({len(tracks)} faixas)', 'source': 'Spotify', 'tracks': tracks}
            except Exception:
                pass
        if fast and fast.get('tracks'):
            return fast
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
                tracks.append({
                    'index': idx,
                    'title': str(ent.get('title') or f'Faixa {idx}'),
                    'artist': str(ent.get('artist') or ent.get('uploader') or ''),
                    'album': str(data.get('title') or ''),
                    'duration_s': int(ent.get('duration') or 0),
                    'isrc': '',
                    'quality': svc,
                    'url': t_url,
                })
            return {'title': str(data.get('title') or svc), 'source': svc, 'tracks': tracks}

    raise ValueError(f'Pré-visualização indisponível para {svc}.')


def match_tracks_to_tidal_flac(tracks: list[dict], tidal_token: str, country_code: str = 'BR') -> tuple[list[dict], int]:
    """Match Spotify/Web tracks to TIDAL lossless FLAC tracks using ISRC first, then normalized artist+title."""
    if not tidal_token:
        raise ValueError('Token TIDAL necessário para buscar equivalentes FLAC.')
    cc = (country_code or 'BR').strip().upper()
    matched_count = 0
    out: list[dict] = []
    for item in tracks:
        copy = dict(item)
        if str(copy.get('url', '')).startswith('https://tidal.com/'):
            out.append(copy)
            continue
        isrc = str(copy.get('isrc') or '').strip().upper()
        title_n = norm(copy.get('title') or '')
        artist_n = norm(copy.get('artist') or '')
        dur = int(copy.get('duration_s') or 0)
        q_str = f'{copy.get("artist", "")} {copy.get("title", "")}'.strip()
        found = None
        if q_str:
            try:
                res = _tidal_get_json(f'search/tracks?query={quote(q_str)}&limit=8&countryCode={cc}', tidal_token, timeout=8)
                candidates = res.get('items') or []
                # 1. Exact ISRC match
                if isrc:
                    found = next((c for c in candidates if str(c.get('isrc') or '').strip().upper() == isrc), None)
                # 2. Normalized artist + title + duration within 4s
                if found is None and title_n:
                    for c in candidates:
                        c_title = norm(c.get('title') or '')
                        c_art = norm((c.get('artist') or {}).get('name') or '')
                        c_dur = int(c.get('duration') or 0)
                        if c_title == title_n and (not artist_n or artist_n in c_art or c_art in artist_n):
                            if dur == 0 or c_dur == 0 or abs(dur - c_dur) <= 4:
                                found = c
                                break
            except Exception:
                found = None
        if found and found.get('id'):
            copy['url'] = f'https://tidal.com/track/{found["id"]}'
            copy['source_override'] = 'TIDAL'
            copy['quality'] = str(found.get('audioQuality') or 'LOSSLESS')
            copy['matched_tidal'] = True
            matched_count += 1
        out.append(copy)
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
    """Lightweight anti-duplicate track/URL cache backed by JSON."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, str] = {}
        self.load()

    def load(self) -> None:
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding='utf-8'))
                if isinstance(loaded, dict):
                    self.data = {str(k): str(v) for k, v in loaded.items()}
            except Exception:
                self.data = {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding='utf-8')
        tmp.replace(self.path)

    def has_valid(self, key: str) -> Path | None:
        p_str = self.data.get(key)
        if not p_str:
            return None
        p = Path(p_str)
        if p.is_file() and p.stat().st_size > 0:
            return p
        return None

    def put(self, key: str, filepath: Path) -> None:
        self.data[key] = str(filepath)
        self.save()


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
