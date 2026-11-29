"""Music Library Manager — Windows desktop front-end for tiddl and spotDL.

The two command-line applications must be installed separately. This front-end
never decrypts protected streams, invents lossless provenance, or stores logins.
"""
from __future__ import annotations

import csv
from datetime import datetime
from importlib import metadata as importlib_metadata
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from PySide6.QtCore import QProcess, QProcessEnvironment, QSettings, Qt, QUrl, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QPalette, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QFrame,
    QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QStackedWidget, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget, QHeaderView, QScrollArea, QAbstractItemView,
)

from lidarr_api import LidarrClient, LidarrError
from prowlarr_api import ProwlarrClient, ProwlarrError, validate_server_url
from qbit_api import QBittorrentClient, QBittorrentError
from dashboard_api import collect_dashboard, summarize, missing_albums, qbit_metrics
from playlist_api import identify_media_url, is_playlist_link, can_submit_url
from jellyfin_api import JellyfinClient, JellyfinError, link_jellyfin_songs
from playlist_sync import SyncStore, MODES, sync_playlist, request_new_albums, export_missing_csv, playlist_key
from flac_matcher import (MatchError, export_spotify_playlist, scan_flacs,
                          apply_local_matches, lidarr_album_matches,
                          find_remote_album_candidates, request_missing_albums, generate_m3u, export_mobile_package)

APP = 'Music Library Manager'
APP_ID = 'MusicLibraryManager'
ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
VALID_TYPES = {'track', 'album', 'playlist', 'artist', 'mix'}
DEFAULT_THREADS = 8
TAB_HOME = 0
TAB_DOWNLOADS = 1
TAB_FLAC_REF = 2
TAB_SYNC = 3
TAB_LIBRARY = 4
TAB_LIDARR = 5
TAB_PROWLARR = 6
TAB_QBIT = 7
TAB_JELLYFIN = 8
TAB_SETTINGS = 9
SPOTIFY_QUALITIES = {
    'm4a_raw': ('m4a', 'disable', 'M4A Alta Qualidade (stream original, sem recodificação — recomendado)'),
    'opus_raw': ('opus', 'disable', 'Opus Alta Qualidade (stream original, alta eficiência)'),
    'mp3_320': ('mp3', '320k', 'MP3 320 kbps (máxima compatibilidade)'),
    'm4a_320': ('m4a', '320k', 'M4A 320 kbps (AAC alta taxa de bits)'),
}
_TIDDL_MAJOR_CACHE: dict[str, int] = {}


def identify_url(raw: str) -> tuple[str, str]:
    """Compatibility wrapper for existing download queue callers."""
    return identify_media_url(raw)


def normalize_tidal_url(raw: str) -> str:
    """Normalize TIDAL web links so both tiddl 2.x and 3.x parse them reliably."""
    cleaned = raw.strip()
    url = urlsplit(cleaned)
    pieces = [x for x in url.path.split('/') if x]
    if pieces and pieces[0].lower() in ('browse', 'view'):
        pieces = pieces[1:]
    if len(pieces) >= 2 and pieces[0].lower() in VALID_TYPES:
        return f'https://listen.tidal.com/{pieces[0].lower()}/{pieces[1]}'
    return cleaned


def detect_tiddl_major(tiddl_bin: str | None = None) -> int:
    """Detect installed tiddl major version (2.x vs 3.x) without touching user home."""
    cache_key = tiddl_bin or '__env__'
    if cache_key in _TIDDL_MAJOR_CACHE:
        return _TIDDL_MAJOR_CACHE[cache_key]
    if not getattr(sys, 'frozen', False):
        try:
            ver = importlib_metadata.version('tiddl')
            major = int(ver.split('.', 1)[0])
            _TIDDL_MAJOR_CACHE[cache_key] = major
            return major
        except Exception:
            pass
    program = tiddl_bin or executable('tiddl')
    if program:
        try:
            env = os.environ.copy()
            env['TIDDL_PATH'] = str(app_data() / 'tiddl')
            env['PYTHONIOENCODING'] = 'utf-8'
            proc = subprocess.run([program, '--help'], capture_output=True, text=True,
                                  env=env, timeout=10, check=False, errors='replace')
            text = (proc.stdout or '') + '\n' + (proc.stderr or '')
            major = 3 if re.search(r'(?m)^\s*download\b', text) else 2
            _TIDDL_MAJOR_CACHE[cache_key] = major
            return major
        except Exception:
            pass
    return 3 if sys.version_info >= (3, 13) else 2


def read_tidal_token_info(config_dir: Path | None = None) -> dict:
    """Read TIDAL auth token state from isolated app dir or user home without mutating files."""
    base = config_dir or (app_data() / 'tiddl')
    candidates = (base / 'tiddl.json', base / 'auth.json', Path.home() / '.tiddl' / 'auth.json', Path.home() / 'tiddl.json')
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                continue
            auth = data.get('auth') if isinstance(data.get('auth'), dict) else data
            token = str(auth.get('token') or auth.get('access_token') or '').strip()
            if token:
                return {
                    'connected': True,
                    'token': token,
                    'refresh_token': str(auth.get('refresh_token') or '').strip(),
                    'expires': int(auth.get('expires') or auth.get('expires_at') or 0),
                    'user_id': str(auth.get('user_id') or '').strip(),
                    'country_code': str(auth.get('country_code') or '').strip(),
                    'source': str(candidate),
                }
        except Exception:
            continue
    return {'connected': False, 'token': '', 'refresh_token': '', 'expires': 0, 'user_id': '', 'country_code': '', 'source': ''}


def is_tidal_logged_in(config_dir: Path | None = None) -> bool:
    """Return True when an isolated or user tiddl auth token file has a non-empty token."""
    return bool(read_tidal_token_info(config_dir).get('connected'))


def parse_tidal_token_payload(raw_text: str) -> dict:
    """Parse either a raw Bearer/access token or pasted JSON (`tiddl.json` / `auth.json`)."""
    raw = raw_text.strip()
    if not raw:
        raise ValueError('Informe ou cole o Token TIDAL.')
    if raw.startswith('{'):
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ValueError('JSON de token TIDAL inválido.') from exc
        if not isinstance(data, dict):
            raise ValueError('JSON de token TIDAL inválido.')
        auth = data.get('auth') if isinstance(data.get('auth'), dict) else data
        token = str(auth.get('token') or auth.get('access_token') or '').strip()
        if not token:
            raise ValueError('O JSON informado não contém o campo "token" / "access_token".')
        if token.lower().startswith('bearer '):
            token = token[7:].strip()
        return {
            'token': token,
            'refresh_token': str(auth.get('refresh_token') or '').strip(),
            'expires': int(auth.get('expires') or auth.get('expires_at') or 0),
            'user_id': str(auth.get('user_id') or '').strip(),
            'country_code': str(auth.get('country_code') or '').strip().upper(),
        }
    if raw.lower().startswith('bearer '):
        raw = raw[7:].strip()
    if len(raw) < 16 or any(ch.isspace() for ch in raw):
        raise ValueError('Token TIDAL inválido. Cole o token completo (sem espaços) ou o JSON do auth.json/tiddl.json.')
    return {'token': raw, 'refresh_token': '', 'expires': 0, 'user_id': '', 'country_code': ''}


def validate_tidal_access_token(access_token: str, timeout: int = 10) -> dict:
    """Verify a TIDAL Bearer token against TIDAL's sessions endpoint and return user/country."""
    token = access_token.strip()
    if token.lower().startswith('bearer '):
        token = token[7:].strip()
    req = Request(
        'https://api.tidal.com/v1/sessions',
        headers={'Authorization': f'Bearer {token}', 'Accept': 'application/json', 'User-Agent': 'MusicLibraryManager/0.7'},
        method='GET',
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode('utf-8', 'replace'))
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise ValueError('Token TIDAL rejeitado ou expirado (HTTP 401/403). Gere ou cole um token ativo.') from exc
        raise ValueError(f'TIDAL respondeu HTTP {exc.code} ao validar o token.') from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ValueError('Não foi possível conectar ao TIDAL para validar o token.') from exc
    except ValueError as exc:
        raise ValueError('Resposta inesperada do TIDAL ao validar o token.') from exc
    return {
        'user_id': str(payload.get('userId') or ''),
        'country_code': str(payload.get('countryCode') or ''),
        'session_id': str(payload.get('sessionId') or ''),
    }


def save_tidal_token(config_dir: Path, music_dir: Path, access_token: str, refresh_token: str = '',
                     user_id: str = '', country_code: str = '', expires: int = 0,
                     quality: str = 'high', covers: bool = True, threads: int = DEFAULT_THREADS) -> dict:
    """Persist TIDAL token atomically for both tiddl 2.x (tiddl.json) and tiddl 3.x (auth.json)."""
    token = access_token.strip()
    if token.lower().startswith('bearer '):
        token = token[7:].strip()
    if not token:
        raise ValueError('Token TIDAL vazio.')
    config_dir.mkdir(parents=True, exist_ok=True)
    music_dir.mkdir(parents=True, exist_ok=True)
    exp = int(expires or 0)
    if exp <= 0:
        # Without a refresh token, avoid epoch 0 so tiddl does not immediately treat it as expired.
        exp = int(time.time()) + (604800 if not refresh_token.strip() else 3600)
    auth_v2 = {
        'token': token,
        'refresh_token': refresh_token.strip(),
        'expires': exp,
        'user_id': str(user_id or '').strip(),
        'country_code': str(country_code or 'US').strip().upper() or 'US',
    }
    write_tiddl_config(config_dir, music_dir, quality, covers, major=2, threads=threads)
    json_path = config_dir / 'tiddl.json'
    loaded = {}
    if json_path.is_file():
        try:
            loaded = json.loads(json_path.read_text(encoding='utf-8'))
        except Exception:
            loaded = {}
    if not isinstance(loaded, dict):
        loaded = {}
    loaded['auth'] = auth_v2
    staging_v2 = config_dir / 'tiddl.json.tmp'
    staging_v2.write_text(json.dumps(loaded, indent=2, ensure_ascii=False), encoding='utf-8')
    staging_v2.replace(json_path)

    auth_v3 = {
        'token': auth_v2['token'],
        'refresh_token': auth_v2['refresh_token'],
        'expires_at': auth_v2['expires'],
        'user_id': auth_v2['user_id'],
        'country_code': auth_v2['country_code'],
    }
    staging_v3 = config_dir / 'auth.json.tmp'
    staging_v3.write_text(json.dumps(auth_v3, indent=2, ensure_ascii=False), encoding='utf-8')
    staging_v3.replace(config_dir / 'auth.json')
    return auth_v2


def clear_tidal_token(config_dir: Path | None = None) -> None:
    """Remove saved TIDAL tokens from isolated tiddl config files."""
    base = config_dir or (app_data() / 'tiddl')
    json_path = base / 'tiddl.json'
    if json_path.is_file():
        try:
            data = json.loads(json_path.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                data['auth'] = {'token': '', 'refresh_token': '', 'expires': 0, 'user_id': '', 'country_code': ''}
                staging = base / 'tiddl.json.tmp'
                staging.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding='utf-8')
                staging.replace(json_path)
        except Exception:
            pass
    auth_path = base / 'auth.json'
    if auth_path.is_file():
        auth_path.unlink(missing_ok=True)


def get_tiddl_auth_client() -> str:
    try:
        import keyring
        return (keyring.get_password(APP_ID, 'tiddl-auth-client') or '').strip()
    except Exception:
        return ''


def save_tiddl_auth_client(value: str) -> None:
    import keyring
    cleaned = value.strip()
    if cleaned and ';' not in cleaned:
        raise ValueError('TIDDL_AUTH deve estar no formato client_id;client_secret.')
    if cleaned:
        keyring.set_password(APP_ID, 'tiddl-auth-client', cleaned)
    else:
        try:
            keyring.delete_password(APP_ID, 'tiddl-auth-client')
        except Exception:
            pass


def tiddl_quality_arg(quality: str, major: int) -> str:
    """Map UI TIDAL quality ('max' or 'high') to the active tiddl CLI token."""
    q = (quality or 'high').strip().lower()
    if q in ('max', 'master'):
        return 'max' if major >= 3 else 'master'
    if q in ('high', 'normal', 'low'):
        return q
    return 'high'


def toml_q(path: Path | str) -> str:
    # JSON quoted strings are compatible TOML basic strings.
    return json.dumps(str(path), ensure_ascii=False)


def app_data() -> Path:
    base = Path(os.environ.get('APPDATA', str(Path.home() / '.config')))
    path = base / APP_ID
    path.mkdir(parents=True, exist_ok=True)
    return path


AUDIO_DOWNLOAD_EXTS = frozenset({'.flac', '.m4a', '.opus', '.mp3', '.ogg'})


def make_download_batch_dir(root: Path, when: datetime | None = None) -> Path:
    """Create a unique timestamped folder (DOWNLOAD FEITO DD-MM-AAAA HH-MM-SS) for flat tracks."""
    root.mkdir(parents=True, exist_ok=True)
    stamp = (when or datetime.now()).strftime('%d-%m-%Y %H-%M-%S')
    base_name = f'DOWNLOAD FEITO {stamp}'
    candidate = root / base_name
    suffix = 2
    while candidate.exists() and any(candidate.iterdir()):
        candidate = root / f'{base_name} ({suffix})'
        suffix += 1
    candidate.mkdir(parents=True, exist_ok=True)
    return candidate


def embed_sidecar_cover_if_missing(audio_path: Path, cover_path: Path) -> bool:
    """Embed cover image into FLAC/M4A/MP3 only when the file does not already carry cover art."""
    if not audio_path.is_file() or not cover_path.is_file():
        return False
    ext = audio_path.suffix.lower()
    mime = 'image/png' if cover_path.suffix.lower() == '.png' else 'image/jpeg'
    raw = cover_path.read_bytes()
    if not raw:
        return False
    try:
        if ext == '.flac':
            from mutagen.flac import FLAC, Picture
            tag = FLAC(audio_path)
            if tag.pictures:
                return False
            pic = Picture()
            pic.type = 3
            pic.mime = mime
            pic.desc = 'Cover'
            pic.data = raw
            tag.add_picture(pic)
            tag.save()
            return True
        if ext == '.m4a':
            from mutagen.mp4 import MP4, MP4Cover
            tag = MP4(audio_path)
            if tag.tags and 'covr' in tag.tags:
                return False
            fmt = MP4Cover.FORMAT_PNG if mime == 'image/png' else MP4Cover.FORMAT_JPEG
            if tag.tags is None:
                tag.add_tags()
            tag.tags['covr'] = [MP4Cover(raw, imageformat=fmt)]
            tag.save()
            return True
        if ext == '.mp3':
            from mutagen.id3 import ID3, APIC, ID3NoHeaderError
            try:
                id3 = ID3(audio_path)
            except ID3NoHeaderError:
                id3 = ID3()
            if id3.getall('APIC'):
                return False
            id3.add(APIC(encoding=3, mime=mime, type=3, desc='Cover', data=raw))
            id3.save(audio_path)
            return True
    except Exception:
        return False
    return False


def flatten_audio_batch(staging_dir: Path, target_dir: Path) -> tuple[list[Path], int]:
    """Move all downloaded audio files directly into target_dir (flat) after ensuring covers."""
    target_dir.mkdir(parents=True, exist_ok=True)
    if not staging_dir.exists():
        return [], 0
    audio_files = sorted(
        (p for p in staging_dir.rglob('*') if p.is_file() and p.suffix.lower() in AUDIO_DOWNLOAD_EXTS and p.stat().st_size > 0),
        key=lambda p: p.as_posix().lower(),
    )
    moved: list[Path] = []
    embedded = 0
    cover_names = ('cover.jpg', 'cover.jpeg', 'cover.png', 'folder.jpg', 'folder.png')
    for src in audio_files:
        for cname in cover_names:
            cand = src.parent / cname
            if cand.is_file() and embed_sidecar_cover_if_missing(src, cand):
                embedded += 1
                break
        dest = target_dir / src.name
        if dest.exists():
            stem, suf = src.stem, src.suffix
            idx = 2
            while dest.exists():
                dest = target_dir / f'{stem} ({idx}){suf}'
                idx += 1
        shutil.move(str(src), str(dest))
        moved.append(dest)
    shutil.rmtree(staging_dir, ignore_errors=True)
    return moved, embedded


def write_tiddl_config(config_dir: Path, music_dir: Path, quality: str, covers: bool,
                       major: int | None = None, threads: int = DEFAULT_THREADS,
                       flat_mode: bool = False) -> None:
    """Write an isolated, app-specific tiddl config (v3 config.toml or v2 tiddl.json)."""
    config_dir.mkdir(parents=True, exist_ok=True)
    music_dir.mkdir(parents=True, exist_ok=True)
    if major is None:
        major = detect_tiddl_major()
    threads = max(1, min(int(threads or DEFAULT_THREADS), 16))
    cli_quality = tiddl_quality_arg(quality, major)
    if major < 3:
        json_path = config_dir / 'tiddl.json'
        existing: dict = {}
        if json_path.is_file():
            try:
                loaded = json.loads(json_path.read_text(encoding='utf-8'))
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception:
                existing = {}
        tpl = (
            {
                'track': '{artist} - {title}',
                'video': '{artist} - {title}',
                'album': '{number:02d}. {artist} - {title}',
                'playlist': '{playlist_number:02d}. {artist} - {title}',
            }
            if flat_mode
            else {
                'track': '{album_artist}/{album}/{number:02d}. {title}',
                'video': '{artist} - {title}',
                'album': '{album_artist}/{album}/{number:02d}. {title}',
                'playlist': '{playlist}/{playlist_number:02d}. {artist} - {title}',
            }
        )
        payload = {
            'template': tpl,
            'download': {
                'quality': cli_quality,
                'path': str(music_dir),
                'threads': threads,
                'singles_filter': 'none',
                'embed_lyrics': True,
                'download_video': False,
                'scan_path': str(music_dir),
                'save_playlist_m3u': not flat_mode,
            },
            'cover': {
                'save': bool(covers),
                'size': 1280,
                'filename': 'cover.jpg',
            },
            'auth': existing.get('auth') if isinstance(existing.get('auth'), dict) else {
                'token': '',
                'refresh_token': '',
                'expires': 0,
                'user_id': '',
                'country_code': '',
            },
            'omit_cache': bool(existing.get('omit_cache', False)),
            'update_mtime': bool(existing.get('update_mtime', False)),
        }
        staging = config_dir / 'tiddl.json.tmp'
        staging.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding='utf-8')
        staging.replace(json_path)
        return

    val = 'true' if covers else 'false'
    if flat_mode:
        v3_tpl = '''[templates]
default = "{item.artist} - {item.title}"
track = "{item.artist} - {item.title}"
album = "{item.number:02d} - {item.artist} - {item.title}"
playlist = "{playlist.index} - {item.artist} - {item.title}"
mix = "{item.artist} - {item.title}"
'''
    else:
        v3_tpl = '''[templates]
default = "{album.artist}/{album.title}/{item.number:02d} - {item.title}"
track = "{album.artist}/{album.title}/{item.number:02d} - {item.title}"
album = "{album.artist}/{album.title}/{item.number:02d} - {item.title}"
playlist = "{playlist.title}/{playlist.index} - {item.artist} - {item.title}"
mix = "Mixes/{mix_id}/{item.artist} - {item.title}"
'''
    cfg = f'''# Configuração gerenciada pelo Music Library Manager.
# Login e tokens são gerenciados pelo próprio tiddl neste diretório.
{v3_tpl}
[download]
track_quality = "{cli_quality}"
video_quality = "fhd"
skip_existing = true
threads_count = {threads}
download_path = {toml_q(music_dir)}
scan_path = {toml_q(music_dir)}
singles_filter = "none"
videos_filter = "none"

[metadata]
enable = true
lyrics = true
cover = {val}

[cover]
save = {val}
size = 1280
allowed = ["album", "playlist"]

[cover.templates]
album = "{{album.artist}}/{{album.title}}/cover"
playlist = "{{playlist.title}}/cover"

[m3u]
save = {'false' if flat_mode else 'true'}
allowed = ["album", "playlist", "mix"]

[m3u.templates]
album = "playlists/{{album.artist}} - {{album.title}}"
playlist = "playlists/{{playlist.title}}"
mix = "playlists/Mix-{{mix_id}}"
'''
    # Write atomically. No third-party config or credentials are overwritten.
    staging = config_dir / 'config.toml.tmp'
    staging.write_text(cfg, encoding='utf-8')
    staging.replace(config_dir / 'config.toml')


def build_tiddl_download_args(url: str, quality: str, music_dir: Path, major: int, threads: int = DEFAULT_THREADS,
                              flat_mode: bool = False) -> list[str]:
    """Build CLI arguments compatible with either tiddl 2.x or tiddl 3.x."""
    clean = normalize_tidal_url(url)
    cli_quality = tiddl_quality_arg(quality, major)
    threads = max(1, min(int(threads or DEFAULT_THREADS), 16))
    if major >= 3:
        return ['download', 'url', clean, '--quality', cli_quality]
    args = ['url', clean, 'download', '--quality', cli_quality, '--path', str(music_dir), '--threads', str(threads), '--lyrics']
    if not flat_mode:
        args.append('--save-m3u')
    return args


def build_spotdl_download_args(url: str, quality_key: str = 'm4a_raw', ffmpeg_path: str | None = None,
                               threads: int = DEFAULT_THREADS, flat_mode: bool = False) -> list[str]:
    """Build high-speed, multi-source spotDL CLI arguments (embeds metadata + cover; never transcodes to FLAC)."""
    fmt, bitrate, _ = SPOTIFY_QUALITIES.get(quality_key, SPOTIFY_QUALITIES['m4a_raw'])
    threads = max(1, min(int(threads or DEFAULT_THREADS), 16))
    out_tpl = '{artists} - {title}.{output-ext}' if flat_mode else '{artist}/{album}/{track-number} - {title}.{output-ext}'
    args = [
        'download', url,
        '--audio', 'youtube-music', 'bandcamp', 'soundcloud', 'youtube',
        '--format', fmt,
        '--bitrate', bitrate,
        '--threads', str(threads),
        '--preload',
        '--yt-dlp-args', '--concurrent-fragments 4 --socket-timeout 15',
        '--output', out_tpl,
        '--simple-tui',
    ]
    if ffmpeg_path:
        args.extend(['--ffmpeg', ffmpeg_path])
    return args


def build_ytdlp_download_args(url: str, svc: str, quality_key: str = 'm4a_raw',
                              ffmpeg_path: str | None = None, flat_mode: bool = False) -> list[str]:
    """Build high-speed yt-dlp CLI arguments with embedded metadata + JPG cover art."""
    out_tpl = (
        '%(artist,uploader)s - %(title)s.%(ext)s'
        if flat_mode
        else '%(uploader,artist)s/%(album,playlist_title)s/%(playlist_index,track_number)02d - %(title)s.%(ext)s'
    )
    args = [
        '--yes-playlist',
        '--ignore-errors',
        '-N', '4',
        '--embed-metadata',
        '--embed-thumbnail',
        '--convert-thumbnails', 'jpg',
        '--add-metadata',
        '-o', out_tpl,
    ]
    if svc == 'Bandcamp':
        # Bandcamp may offer FLAC directly for free/purchased releases; never transcode lossy to FLAC.
        args.extend(['-f', 'flac/bestaudio/best'])
    else:
        fmt, bitrate, _ = SPOTIFY_QUALITIES.get(quality_key, SPOTIFY_QUALITIES['m4a_raw'])
        if fmt == 'm4a' and bitrate == 'disable':
            args.extend(['-f', 'bestaudio[ext=m4a]/bestaudio/best'])
        elif fmt == 'opus' and bitrate == 'disable':
            args.extend(['-f', 'bestaudio[ext=webm]/bestaudio[acodec=opus]/bestaudio/best'])
        else:
            args.extend(['-f', 'bestaudio/best', '-x', '--audio-format', fmt, '--audio-quality', '0'])
    if ffmpeg_path:
        args.extend(['--ffmpeg-location', str(Path(ffmpeg_path).resolve().parent)])
    args.append(url)
    return args


def build_streamrip_download_args(url: str, music_dir: Path) -> list[str]:
    """Build streamrip (`rip`) CLI arguments for Qobuz/Deezer lossless FLAC downloads."""
    return ['-f', str(music_dir), '-q', '4', 'url', url]


def executable(name: str) -> str | None:
    """Prefer the executable next to the active Python or project .venv/Scripts."""
    py_dir = Path(sys.executable).resolve().parent
    app_dir = Path(__file__).resolve().parent
    possible_dirs = [
        py_dir,
        py_dir / '.venv' / 'Scripts',
        py_dir.parent / '.venv' / 'Scripts',
        app_dir / '.venv' / 'Scripts',
    ]
    for root in possible_dirs:
        for filename in [f'{name}.exe', name]:
            candidate = root / filename
            if candidate.exists():
                return str(candidate)
    return shutil.which(name)


def flac_audit(filepath: Path) -> tuple[str, str, str, str]:
    """Return display title, format, actual signal parameters and cover flag."""
    if filepath.suffix.lower() == '.flac':
        from mutagen.flac import FLAC
        data = FLAC(filepath)
        title = (data.get('title') or [filepath.stem])[0]
        return str(title), 'FLAC', f'{data.info.bits_per_sample} bits / {data.info.sample_rate / 1000:g} kHz', ('Sim' if data.pictures else 'Não')
    if filepath.suffix.lower() in {'.m4a', '.mp3', '.opus', '.ogg'}:
        from mutagen import File
        data = File(filepath)
        easy = File(filepath, easy=True)
        codec = filepath.suffix[1:].upper()
        rate = getattr(getattr(data, 'info', None), 'bitrate', 0)
        quality = f'~{round(rate / 1000)} kbps (não verificado lossless)' if rate else 'Qualidade não verificada'
        cover = 'Não verificada'
        title = filepath.stem
        if easy and easy.get('title'):
            title = str(easy['title'][0])
        elif data and data.tags and codec == 'M4A':
            raw_title = data.tags.get('©nam')
            if isinstance(raw_title, list) and raw_title:
                title = str(raw_title[0])
        if data and data.tags:
            cover = 'Sim' if ('covr' in data.tags or any(str(k).startswith(('APIC', 'metadata_block_picture')) for k in data.tags.keys())) else 'Não'
        return str(title), codec, quality, cover
    raise ValueError('Extensão não compatível')


QSS = '''
QWidget { background: #121212; color: #ffffff; font-family: "Segoe UI"; font-size: 12px; }
QMainWindow, QWidget#shell { background: #000000; }
QFrame#topbar, QFrame#bottombar { background: #000000; border: none; }
QFrame#sidebar, QFrame#mainstage, QFrame#rightpanel { background: #121212; border: 1px solid #1e1e1e; border-radius: 10px; }
QFrame#card { background: #181818; border: 1px solid #262626; border-radius: 10px; }
QFrame#hero { background: qlineargradient(x1:0,y1:0,x2:1,y2:1, stop:0 #14532d, stop:0.55 #166534, stop:1 #113a24); border: 1px solid #1e7d45; border-radius: 12px; }
QFrame#hero QLabel, QFrame#hero QLineEdit { background: transparent; }
QFrame#hero QLineEdit { background: rgba(0, 0, 0, 0.45); border: 1px solid rgba(255,255,255,0.2); border-radius: 18px; padding: 9px 14px; color: #ffffff; }
QLabel { background: transparent; }
QLabel#headline { font-size: 22px; font-weight: 800; color: #ffffff; }
QLabel#sub { font-size: 12px; color: #b3b3b3; }
QLabel#pill { background: #1f1f1f; border: 1px solid #2e2e2e; border-radius: 14px; padding: 5px 11px; color: #1ed760; font-weight: 600; }
QLabel#pillwarn { background: #261e12; border: 1px solid #6b4f1d; border-radius: 14px; padding: 5px 11px; color: #f6c96e; font-weight: 600; }
QPushButton { border-radius: 16px; border: 1px solid #333333; background: #242424; color: #ffffff; padding: 8px 15px; font-weight: 600; }
QPushButton:hover { background: #2f2f2f; border-color: #444444; }
QPushButton:pressed { background: #3a3a3a; }
QPushButton:disabled { color: #6a6a6a; background: #181818; }
QPushButton#primary { background: #1ed760; border: 1px solid #1ed760; color: #000000; font-weight: 700; }
QPushButton#primary:hover { background: #3be477; border-color: #3be477; }
QPushButton#chip { border-radius: 14px; border: none; background: #232323; color: #e5e5e5; padding: 6px 13px; font-size: 12px; font-weight: 600; }
QPushButton#chip:hover { background: #2e2e2e; }
QPushButton#chip:checked { background: #ffffff; color: #000000; }
QPushButton#tile { text-align: left; border-radius: 8px; border: 1px solid #262626; background: #202020; padding: 10px 12px; font-weight: 700; }
QPushButton#tile:hover { background: #2b2b2b; border-color: #383838; }
QPushButton#side { text-align: left; border: none; border-radius: 8px; background: transparent; padding: 9px 11px; color: #b3b3b3; font-weight: 600; }
QPushButton#side:hover { background: #1f1f1f; color: #ffffff; }
QPushButton#side:checked { background: #282828; color: #1ed760; font-weight: 700; }
QPushButton#navcircle { border-radius: 16px; border: none; background: #181818; color: #ffffff; min-width: 32px; max-width: 32px; min-height: 32px; max-height: 32px; padding: 0; font-size: 14px; font-weight: 700; }
QPushButton#navcircle:hover { background: #282828; }
QPushButton#navcircle:disabled { color: #555555; background: #101010; }
QLineEdit#omnibar { background: #1f1f1f; border: 1px solid #2e2e2e; border-radius: 19px; padding: 9px 16px; color: #ffffff; font-size: 13px; }
QLineEdit#omnibar:focus { border: 1px solid #ffffff; background: #262626; }
QLabel#statvalue { color: #1ed760; font-size: 22px; font-weight: 800; }
QLabel#statlabel { color: #b3b3b3; font-size: 11px; }
QScrollArea { border:none; background:transparent; }
QTableWidget::item:selected { background: #284b36; color: #ffffff; }
QComboBox QAbstractItemView { background: #242424; selection-background-color: #1ed760; selection-color: #000000; }
QLineEdit, QPlainTextEdit, QComboBox { background: #1a1a1a; border: 1px solid #303030; border-radius: 8px; padding: 8px 10px; selection-background-color: #1ed760; selection-color: #000000; color: #ffffff; }
QPlainTextEdit { font-family: 'Consolas'; font-size: 11px; }
QTableWidget { background: #141414; alternate-background-color: #1a1a1a; border: 1px solid #262626; border-radius: 8px; gridline-color: #222222; }
QHeaderView::section { background: #1c1c1c; padding: 8px; border: none; border-bottom: 1px solid #2e2e2e; font-weight: 700; color: #b3b3b3; }
QProgressBar { background: #2a2a2a; border: 0; border-radius: 4px; height: 6px; }
QProgressBar::chunk { background: #1ed760; border-radius: 4px; }
QCheckBox { spacing: 9px; background: transparent; }
QTabWidget::pane { border: 1px solid #262626; border-radius: 8px; background: #141414; }
QTabBar::tab { background: #1f1f1f; color: #b3b3b3; padding: 8px 14px; border-top-left-radius: 8px; border-top-right-radius: 8px; margin-right: 4px; }
QTabBar::tab:selected { background: #282828; color: #1ed760; font-weight: 700; }
'''


class LidarrWorker(QThread):
    """Run HTTP or background tasks off the main UI thread."""
    done = Signal(object, object)  # result, exception

    def __init__(self, func, parent=None):
        super().__init__(parent)
        self.func = func

    def run(self):
        try:
            self.done.emit(self.func(), None)
        except Exception as exc:
            self.done.emit(None, str(exc))


class TidalTokenDialog(QDialog):
    """In-app TIDAL Token & OAuth Device Login manager for FLAC downloads."""
    tokenUpdated = Signal()

    def __init__(self, parent: 'MainWindow'):
        super().__init__(parent)
        self.host = parent
        self.setWindowTitle('Token & Conta TIDAL (FLAC Lossless)')
        self.resize(620, 560)
        self._cancel_poll = False
        self._workers: set[LidarrWorker] = set()

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        head = QLabel('Conectar TIDAL para baixar músicas em FLAC Lossless')
        head.setStyleSheet('font-size:16px;font-weight:800;color:#ffffff;')
        layout.addWidget(head)

        self.status_lbl = QLabel('Verificando token...')
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setObjectName('pill')
        layout.addWidget(self.status_lbl)

        # Card 1: Browser OAuth Login (1-click)
        oauth_box = QFrame()
        oauth_box.setObjectName('card')
        ol = QVBoxLayout(oauth_box)
        ol.addWidget(QLabel('1. Login rápido pelo navegador (recomendado)'))
        oauth_hint = QLabel('Abre o link oficial de autorização do TIDAL no seu navegador e salva o token automaticamente na pasta isolada do app.')
        oauth_hint.setObjectName('sub')
        oauth_hint.setWordWrap(True)
        ol.addWidget(oauth_hint)
        orow = QHBoxLayout()
        self.browser_btn = QPushButton('Conectar TIDAL pelo navegador')
        self.browser_btn.setObjectName('primary')
        self.browser_btn.clicked.connect(self._start_browser_auth)
        orow.addWidget(self.browser_btn)
        self.console_btn = QPushButton('Abrir terminal (tiddl auth login)')
        self.console_btn.clicked.connect(self._open_console_login)
        orow.addWidget(self.console_btn)
        ol.addLayout(orow)
        self.device_lbl = QLabel('')
        self.device_lbl.setObjectName('sub')
        self.device_lbl.setWordWrap(True)
        self.device_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        ol.addWidget(self.device_lbl)
        layout.addWidget(oauth_box)

        # Card 2: Manual Token / JSON schema
        tok_box = QFrame()
        tok_box.setObjectName('card')
        tl = QVBoxLayout(tok_box)
        tl.addWidget(QLabel('2. Inserir ou colar Token TIDAL manualmente'))
        tok_hint = QLabel('Aceita Access Token, header "Bearer ..." ou conteúdo JSON de auth.json / tiddl.json.')
        tok_hint.setObjectName('sub')
        tok_hint.setWordWrap(True)
        tl.addWidget(tok_hint)

        form = QFormLayout()
        self.token_input = QLineEdit()
        self.token_input.setEchoMode(QLineEdit.Password)
        self.token_input.setPlaceholderText('Cole aqui o Access Token, "Bearer ..." ou JSON')
        form.addRow('Token / JSON:', self.token_input)

        self.refresh_input = QLineEdit()
        self.refresh_input.setEchoMode(QLineEdit.Password)
        self.refresh_input.setPlaceholderText('Opcional: Refresh Token (para renovação automática)')
        form.addRow('Refresh Token:', self.refresh_input)

        meta_row = QHBoxLayout()
        self.user_id_input = QLineEdit()
        self.user_id_input.setPlaceholderText('Preenchido ao validar')
        self.country_input = QLineEdit()
        self.country_input.setPlaceholderText('BR / US')
        self.country_input.setMaximumWidth(90)
        meta_row.addWidget(self.user_id_input, stretch=1)
        meta_row.addWidget(QLabel('País:'))
        meta_row.addWidget(self.country_input)
        form.addRow('User ID:', meta_row)

        self.client_auth_input = QLineEdit(get_tiddl_auth_client())
        self.client_auth_input.setEchoMode(QLineEdit.Password)
        self.client_auth_input.setPlaceholderText('Opcional: client_id;client_secret (TIDDL_AUTH no cofre)')
        form.addRow('TIDDL_AUTH:', self.client_auth_input)
        tl.addLayout(form)

        brow = QHBoxLayout()
        self.save_btn = QPushButton('Validar e Salvar Token')
        self.save_btn.setObjectName('primary')
        self.save_btn.clicked.connect(self._validate_and_save)
        brow.addWidget(self.save_btn)
        imp_btn = QPushButton('Importar .json...')
        imp_btn.clicked.connect(self._import_json)
        brow.addWidget(imp_btn)
        self.show_chk = QCheckBox('Mostrar')
        self.show_chk.toggled.connect(self._toggle_echo)
        brow.addWidget(self.show_chk)
        clear_btn = QPushButton('Desconectar')
        clear_btn.clicked.connect(self._clear_token)
        brow.addWidget(clear_btn)
        tl.addLayout(brow)
        layout.addWidget(tok_box)

        close_row = QHBoxLayout()
        close_row.addStretch()
        close_btn = QPushButton('Fechar')
        close_btn.clicked.connect(self.accept)
        close_row.addWidget(close_btn)
        layout.addLayout(close_row)

        self._refresh_status()

    def _toggle_echo(self, checked: bool):
        mode = QLineEdit.Normal if checked else QLineEdit.Password
        self.token_input.setEchoMode(mode)
        self.refresh_input.setEchoMode(mode)
        self.client_auth_input.setEchoMode(mode)

    def _refresh_status(self):
        info = read_tidal_token_info()
        if info['connected']:
            uid = info['user_id'] or '?'
            cc = info['country_code'] or '?'
            self.status_lbl.setText(f'TIDAL conectado ✓  (User ID: {uid} • País: {cc})')
            self.status_lbl.setObjectName('pill')
            self.user_id_input.setText(info['user_id'])
            self.country_input.setText(info['country_code'])
        else:
            self.status_lbl.setText('Nenhum token TIDAL ativo. Conecte pelo navegador ou cole seu token abaixo.')
            self.status_lbl.setObjectName('pillwarn')
        self.status_lbl.style().unpolish(self.status_lbl)
        self.status_lbl.style().polish(self.status_lbl)

    def _run_bg(self, fn, on_done):
        job = LidarrWorker(fn, self)
        self._workers.add(job)
        def done(res, err):
            on_done(res, err)
        def cleanup():
            self._workers.discard(job)
            job.deleteLater()
        job.done.connect(done)
        job.finished.connect(cleanup)
        job.start()

    def _start_browser_auth(self):
        try:
            import tiddl.auth as tauth
        except ImportError:
            self._open_console_login()
            return
        self.browser_btn.setEnabled(False)
        self._cancel_poll = False
        self.device_lbl.setText('Solicitando código de autorização ao TIDAL...')
        custom_auth = self.client_auth_input.text().strip()
        if custom_auth and ';' in custom_auth:
            os.environ['TIDDL_AUTH'] = custom_auth

        def step():
            dev = tauth.getDeviceAuth()
            return dev

        def ready(dev, err):
            if err or not dev:
                self.browser_btn.setEnabled(True)
                self.device_lbl.setText('Falha ao iniciar login no navegador: ' + str(err))
                return
            uri = f'https://{dev.verificationUriComplete}'
            self.device_lbl.setText(f'Acesse: {uri}\nCódigo: {dev.userCode}\nAguardando autorização no navegador...')
            QDesktopServices.openUrl(QUrl(uri))

            def poll():
                deadline = time.time() + int(dev.expiresIn or 300)
                interval = max(2, int(dev.interval or 3))
                while not self._cancel_poll and time.time() < deadline:
                    time.sleep(interval)
                    try:
                        tok = tauth.getToken(dev.deviceCode)
                        return tok
                    except Exception as exc:
                        err_code = getattr(exc, 'error', '')
                        if err_code == 'authorization_pending':
                            continue
                        raise
                raise ValueError('Tempo limite expirado ou cancelado.')

            def poll_done(tok, poll_err):
                self.browser_btn.setEnabled(True)
                if poll_err or not tok:
                    self.device_lbl.setText('Login não concluído: ' + str(poll_err))
                    return
                root = self.host.choose_base()
                save_tidal_token(
                    app_data() / 'tiddl', root / 'TIDAL',
                    tok.access_token, tok.refresh_token,
                    str(tok.user.userId), tok.user.countryCode,
                    int(time.time()) + int(tok.expires_in or 3600),
                    str(self.host.quality.currentData()),
                    self.host.covers.isChecked(),
                    self.host._current_threads(),
                )
                self.device_lbl.setText('Autorizado e token TIDAL salvo com sucesso!')
                self._refresh_status()
                self.tokenUpdated.emit()

            self._run_bg(poll, poll_done)

        self._run_bg(step, ready)

    def _open_console_login(self):
        self.host.open_tidal_console_login()

    def _import_json(self):
        file_path, _ = QFileDialog.getOpenFileName(self, 'Importar arquivo de token TIDAL', str(Path.home()), 'JSON (*.json)')
        if not file_path:
            return
        try:
            text = Path(file_path).read_text(encoding='utf-8')
            parsed = parse_tidal_token_payload(text)
            self.token_input.setText(parsed['token'])
            if parsed['refresh_token']:
                self.refresh_input.setText(parsed['refresh_token'])
            if parsed['user_id']:
                self.user_id_input.setText(parsed['user_id'])
            if parsed['country_code']:
                self.country_input.setText(parsed['country_code'])
            self.device_lbl.setText('Arquivo lido. Clique em "Validar e Salvar Token".')
        except Exception as exc:
            QMessageBox.warning(self, APP, str(exc))

    def _validate_and_save(self):
        try:
            custom_auth = self.client_auth_input.text().strip()
            if custom_auth or get_tiddl_auth_client():
                save_tiddl_auth_client(custom_auth)
            parsed = parse_tidal_token_payload(self.token_input.text())
        except Exception as exc:
            QMessageBox.warning(self, APP, str(exc))
            return

        token = parsed['token']
        refresh = self.refresh_input.text().strip() or parsed['refresh_token']
        uid = self.user_id_input.text().strip() or parsed['user_id']
        cc = self.country_input.text().strip().upper() or parsed['country_code']
        exp = parsed['expires']

        self.save_btn.setEnabled(False)
        self.device_lbl.setText('Validando token junto à API TIDAL...')

        def task():
            session = validate_tidal_access_token(token)
            return session

        def done(session, err):
            self.save_btn.setEnabled(True)
            if err:
                ans = QMessageBox.question(
                    self, 'Validação TIDAL',
                    f'Não foi possível validar o token online:\n{err}\n\nDeseja salvar mesmo assim?',
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
                )
                if ans != QMessageBox.Yes:
                    self.device_lbl.setText('Token não salvo.')
                    return
                session = {'user_id': uid, 'country_code': cc}
            final_uid = session.get('user_id') or uid
            final_cc = session.get('country_code') or cc or 'BR'
            root = self.host.choose_base()
            save_tidal_token(
                app_data() / 'tiddl', root / 'TIDAL',
                token, refresh, final_uid, final_cc, exp,
                str(self.host.quality.currentData()),
                self.host.covers.isChecked(),
                self.host._current_threads(),
            )
            self.token_input.clear()
            self.refresh_input.clear()
            self.device_lbl.setText(f'Token TIDAL salvo com sucesso! (User ID: {final_uid or "?"}, País: {final_cc})')
            self._refresh_status()
            self.tokenUpdated.emit()

        self._run_bg(task, done)

    def _clear_token(self):
        clear_tidal_token(app_data() / 'tiddl')
        self.token_input.clear()
        self.refresh_input.clear()
        self.user_id_input.clear()
        self.country_input.clear()
        self.device_lbl.setText('Token TIDAL removido da pasta isolada do aplicativo.')
        self._refresh_status()
        self.tokenUpdated.emit()

    def closeEvent(self, event):
        self._cancel_poll = True
        super().closeEvent(event)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('Music Library Manager v0.7 — FLAC Lossless & Alta Qualidade • Visual Moderno')
        self.resize(1340, 860)
        self.setMinimumSize(1020, 700)
        self.settings = QSettings('LocalDesktop', APP_ID)
        default_base = Path.home() / 'Music' / 'Music Library Manager'
        self.base = Path(self.settings.value('output', str(default_base)))
        try:
            self.base.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        if not self.settings.value('output'):
            self.settings.setValue('output', str(self.base))
        if not self.settings.value('flacFolder'):
            self.settings.setValue('flacFolder', str(self.base))
        self.queue: list[tuple] = []
        self.last_download_dir: Path | None = None
        self.nav_history: list[int] = [TAB_HOME]
        self.nav_pos: int = 0
        self.lidarr_artists = []
        self.lidarr_albums = []
        self.lidarr_queue = []
        self.lidarr_import_lists = []
        self.lidarr_threads = set()  # Inclui também os workers Prowlarr/qBittorrent.
        self.qbit_rows = []
        self.prowlarr_rows = []
        self.active: QProcess | None = None
        self.shutting_down = False
        self.scan_rows: list[tuple[str, str, str, str, str]] = []
        self.dashboard_busy = False
        self.dashboard_refresh_job = None
        self.flac_songs = []
        self.sync_store = SyncStore(app_data() / 'playlist_sync.sqlite3')
        self.sync_busy = False
        self.sync_auto_queue = []
        self.flac_catalog_albums = {}
        self.flac_busy = False
        self.flac_metadata_url = ''
        self.jellyfin_items = []
        self.jellyfin_busy = False
        self._build()
        self._refresh_deps()
        self.dashboard_timer = QTimer(self)
        self.dashboard_timer.timeout.connect(self.refresh_dashboard)
        self.dashboard_interval.setCurrentIndex(max(0, self.dashboard_interval.findData(int(self.settings.value('dashboardInterval', 60)))))
        self._set_dashboard_interval()
        QTimer.singleShot(250, self.refresh_dashboard)
        self.sync_timer = QTimer(self)
        self.sync_timer.timeout.connect(self.sync_auto_tick)
        self.sync_interval.setCurrentIndex(max(0,self.sync_interval.findData(int(self.settings.value('syncMinutes',0)))))
        self.set_sync_interval()
        QTimer.singleShot(500,self.refresh_sync_list)

    def _build(self):
        shell = QWidget()
        shell.setObjectName('shell')
        root_v = QVBoxLayout(shell)
        root_v.setContentsMargins(8, 8, 8, 8)
        root_v.setSpacing(8)
        self.setCentralWidget(shell)

        # ---- Top Global Header (Spotify Desktop style) ----
        topbar = QFrame()
        topbar.setObjectName('topbar')
        topbar.setFixedHeight(50)
        tb = QHBoxLayout(topbar)
        tb.setContentsMargins(6, 2, 6, 2)
        tb.setSpacing(8)

        self.back_btn = QPushButton('‹')
        self.back_btn.setObjectName('navcircle')
        self.back_btn.setToolTip('Voltar')
        self.back_btn.clicked.connect(self._nav_back)
        tb.addWidget(self.back_btn)

        self.fwd_btn = QPushButton('›')
        self.fwd_btn.setObjectName('navcircle')
        self.fwd_btn.setToolTip('Avançar')
        self.fwd_btn.clicked.connect(self._nav_forward)
        tb.addWidget(self.fwd_btn)

        home_btn = QPushButton('⌂')
        home_btn.setObjectName('navcircle')
        home_btn.setToolTip('Início rápido')
        home_btn.clicked.connect(lambda: self._switch(TAB_HOME))
        tb.addWidget(home_btn)

        tb.addSpacing(8)
        self.omni_input = QLineEdit()
        self.omni_input.setObjectName('omnibar')
        self.omni_input.setPlaceholderText('O que você quer baixar? Cole link TIDAL (FLAC), Spotify (Alta Qualidade), Qobuz, Deezer, Bandcamp ou YT Music...')
        self.omni_input.returnPressed.connect(self._omni_download)
        tb.addWidget(self.omni_input, stretch=1)

        omni_dl_btn = QPushButton('⬇ Baixar')
        omni_dl_btn.setObjectName('primary')
        omni_dl_btn.clicked.connect(self._omni_download)
        tb.addWidget(omni_dl_btn)

        omni_ref_btn = QPushButton('◇ Ref. FLAC')
        omni_ref_btn.setToolTip('Usar playlist do Spotify como referência para montar coleção FLAC')
        omni_ref_btn.clicked.connect(self._omni_ref)
        tb.addWidget(omni_ref_btn)

        tb.addSpacing(6)
        self.top_tidal_btn = QPushButton('🔑 Token TIDAL')
        self.top_tidal_btn.clicked.connect(self.tidal_login)
        tb.addWidget(self.top_tidal_btn)

        self.dep = QLabel('Verificando...')
        self.dep.setObjectName('pill')
        tb.addWidget(self.dep)

        gear_btn = QPushButton('⚙')
        gear_btn.setObjectName('navcircle')
        gear_btn.setToolTip('Configurações')
        gear_btn.clicked.connect(lambda: self._switch(TAB_SETTINGS))
        tb.addWidget(gear_btn)

        root_v.addWidget(topbar)

        # ---- 3-Column Body ----
        columns = QHBoxLayout()
        columns.setContentsMargins(0, 0, 0, 0)
        columns.setSpacing(8)

        # Left Panel: Sua Biblioteca & Navegação
        aside = QFrame()
        aside.setObjectName('sidebar')
        aside.setFixedWidth(248)
        aside_layout = QVBoxLayout(aside)
        aside_layout.setContentsMargins(12, 14, 12, 12)
        aside_layout.setSpacing(8)

        lib_head = QHBoxLayout()
        brand = QLabel('Sua Biblioteca')
        brand.setStyleSheet('font-size:15px; font-weight:800; color:#ffffff;')
        lib_head.addWidget(brand)
        lib_head.addStretch()
        new_ref_btn = QPushButton('+ Nova Ref.')
        new_ref_btn.setObjectName('chip')
        new_ref_btn.clicked.connect(lambda: self._switch(TAB_SYNC))
        lib_head.addWidget(new_ref_btn)
        aside_layout.addLayout(lib_head)

        side_chips = QHBoxLayout()
        side_chips.setSpacing(6)
        self.side_chip_btns = {}
        for key, label in [('all', 'Tudo'), ('flac', 'FLAC'), ('srv', 'Servidores')]:
            ch = QPushButton(label)
            ch.setObjectName('chip')
            ch.setCheckable(True)
            ch.setChecked(key == 'all')
            ch.clicked.connect(lambda _=False, k=key: self._filter_sidebar(k))
            self.side_chip_btns[key] = ch
            side_chips.addWidget(ch)
        side_chips.addStretch()
        aside_layout.addLayout(side_chips)

        self.nav = []
        self.nav_groups: dict[int, str] = {}
        nav_entries = [
            (TAB_HOME, 'Início rápido', '⌂', 'all'),
            (TAB_DOWNLOADS, 'Downloads', '⇩', 'flac'),
            (TAB_FLAC_REF, 'Playlist Referência', '◇', 'flac'),
            (TAB_SYNC, 'Sincronização', '↻', 'flac'),
            (TAB_LIBRARY, 'Biblioteca local', '♫', 'flac'),
            (TAB_LIDARR, 'Lidarr', '▦', 'srv'),
            (TAB_PROWLARR, 'Prowlarr', '◎', 'srv'),
            (TAB_QBIT, 'qBittorrent', '⇣', 'srv'),
            (TAB_JELLYFIN, 'Jellyfin', '◉', 'srv'),
            (TAB_SETTINGS, 'Configurações', '⚙', 'all'),
        ]
        for idx, title, symbol, grp in nav_entries:
            btn = QPushButton(f'{symbol}   {title}')
            btn.setObjectName('side')
            btn.setCheckable(True)
            btn.clicked.connect(lambda checked=False, index=idx: self._switch(index))
            self.nav.append(btn)
            self.nav_groups[idx] = grp
            aside_layout.addWidget(btn)

        token_side_btn = QPushButton('🔑   Token TIDAL (FLAC)')
        token_side_btn.setObjectName('side')
        token_side_btn.clicked.connect(self.tidal_login)
        aside_layout.addWidget(token_side_btn)

        aside_layout.addStretch()
        disclaimer = QLabel('Autoconfigurado: cole qualquer link acima ou escolha um fluxo ao lado.\n\nFLAC real: TIDAL (Token), Qobuz/Deezer, Bandcamp ou Lidarr.')
        disclaimer.setWordWrap(True)
        disclaimer.setObjectName('sub')
        aside_layout.addWidget(disclaimer)
        columns.addWidget(aside)

        # Center Panel: Main Stage
        center_frame = QFrame()
        center_frame.setObjectName('mainstage')
        cv = QVBoxLayout(center_frame)
        cv.setContentsMargins(18, 16, 18, 14)
        cv.setSpacing(10)
        self.stack = QStackedWidget()
        cv.addWidget(self.stack, stretch=1)
        columns.addWidget(center_frame, stretch=1)

        # Right Panel: Now Active / Cover / Token & Live Queue
        right_panel = QFrame()
        right_panel.setObjectName('rightpanel')
        right_panel.setFixedWidth(286)
        rp = QVBoxLayout(right_panel)
        rp.setContentsMargins(14, 14, 14, 14)
        rp.setSpacing(10)
        rp_title = QLabel('Atividade & Detalhes')
        rp_title.setStyleSheet('font-size:14px; font-weight:800; color:#ffffff;')
        rp.addWidget(rp_title)

        self.right_cover = QLabel('♫')
        self.right_cover.setFixedSize(256, 200)
        self.right_cover.setAlignment(Qt.AlignCenter)
        self.right_cover.setStyleSheet('background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #1d3b2a,stop:1 #161626); color:#1ed760; font-size:56px; border-radius:10px;')
        rp.addWidget(self.right_cover)

        self.right_track_title = QLabel('Pronto para baixar')
        self.right_track_title.setStyleSheet('font-size:15px; font-weight:800; color:#ffffff;')
        self.right_track_title.setWordWrap(True)
        rp.addWidget(self.right_track_title)

        self.right_track_meta = QLabel('Cole um link na barra superior ou no Início rápido.')
        self.right_track_meta.setObjectName('sub')
        self.right_track_meta.setWordWrap(True)
        rp.addWidget(self.right_track_meta)

        tok_card = self._card(rp)
        tok_card.addWidget(QLabel('TOKEN TIDAL (FLAC)'))
        self.right_tidal_status = QLabel('Verificando token...')
        self.right_tidal_status.setObjectName('sub')
        self.right_tidal_status.setWordWrap(True)
        tok_card.addWidget(self.right_tidal_status)
        tok_btn = QPushButton('Gerenciar Token / Login')
        tok_btn.setObjectName('primary')
        tok_btn.clicked.connect(self.tidal_login)
        tok_card.addWidget(tok_btn)

        q_card = self._card(rp)
        q_card.addWidget(QLabel('FILA & RESUMO'))
        self.right_queue_summary = QLabel('Nenhuma tarefa na fila')
        self.right_queue_summary.setObjectName('sub')
        self.right_queue_summary.setWordWrap(True)
        q_card.addWidget(self.right_queue_summary)
        rp_btns = QHBoxLayout()
        rp_dl_btn = QPushButton('Ver fila')
        rp_dl_btn.clicked.connect(lambda: self._switch(TAB_DOWNLOADS))
        rp_btns.addWidget(rp_dl_btn)
        rp_open_btn = QPushButton('Abrir pasta')
        rp_open_btn.clicked.connect(self.open_folder)
        rp_btns.addWidget(rp_open_btn)
        q_card.addLayout(rp_btns)
        rp.addStretch()
        columns.addWidget(right_panel)

        root_v.addLayout(columns, stretch=1)

        # ---- Bottom Bar (Player/Status bar style) ----
        bottombar = QFrame()
        bottombar.setObjectName('bottombar')
        bottombar.setFixedHeight(58)
        bb = QHBoxLayout(bottombar)
        bb.setContentsMargins(10, 4, 10, 4)
        bb.setSpacing(14)

        left_info = QVBoxLayout()
        left_info.setSpacing(1)
        self.bottom_title = QLabel('Music Library Manager • Autoconfigurado')
        self.bottom_title.setStyleSheet('font-weight:700; color:#ffffff;')
        self.bottom_sub = QLabel(f'Destino: {self.base}')
        self.bottom_sub.setObjectName('sub')
        left_info.addWidget(self.bottom_title)
        left_info.addWidget(self.bottom_sub)
        bb.addLayout(left_info, stretch=1)

        center_ctl = QVBoxLayout()
        center_ctl.setSpacing(4)
        ctl_row = QHBoxLayout()
        ctl_row.addStretch()
        b_dl = QPushButton('⇩ Fila')
        b_dl.setObjectName('chip')
        b_dl.clicked.connect(lambda: self._switch(TAB_DOWNLOADS))
        ctl_row.addWidget(b_dl)
        b_cancel = QPushButton('⏹ Cancelar')
        b_cancel.setObjectName('chip')
        b_cancel.clicked.connect(self.cancel)
        ctl_row.addWidget(b_cancel)
        ctl_row.addStretch()
        center_ctl.addLayout(ctl_row)
        self.bottom_progress = QProgressBar()
        self.bottom_progress.setRange(0, 100)
        self.bottom_progress.setValue(0)
        self.bottom_progress.setFixedWidth(320)
        center_ctl.addWidget(self.bottom_progress, alignment=Qt.AlignCenter)
        bb.addLayout(center_ctl)

        right_ctl = QHBoxLayout()
        right_ctl.setSpacing(8)
        self.bottom_speed_pill = QLabel('8 conexões')
        self.bottom_speed_pill.setObjectName('pill')
        right_ctl.addWidget(self.bottom_speed_pill)
        b_folder = QPushButton('📁 Pasta')
        b_folder.setObjectName('chip')
        b_folder.clicked.connect(self.open_folder)
        right_ctl.addWidget(b_folder)
        bb.addLayout(right_ctl, stretch=1)
        bb.setAlignment(right_ctl, Qt.AlignRight)

        root_v.addWidget(bottombar)

        self._make_dashboard()      # 0 TAB_HOME
        self._make_downloads()      # 1 TAB_DOWNLOADS
        self._make_flac_finder()    # 2 TAB_FLAC_REF
        self._make_sync()           # 3 TAB_SYNC
        self._make_library()        # 4 TAB_LIBRARY
        self._make_lidarr()         # 5 TAB_LIDARR
        self._make_prowlarr()       # 6 TAB_PROWLARR
        self._make_qbit()           # 7 TAB_QBIT
        self._make_jellyfin()       # 8 TAB_JELLYFIN
        self._make_settings()       # 9 TAB_SETTINGS
        self._apply_responsive_wraps()
        self._switch(TAB_HOME, record=False)

    def _apply_responsive_wraps(self):
        """Ensure stacked tab descriptions, combos and frames wrap/shrink inside the center column."""
        for lbl in self.stack.findChildren(QLabel):
            if lbl.objectName() in ('pill', 'badge_ok', 'badge_warn', 'badge_muted'):
                continue
            lbl.setMinimumWidth(0)
            parent = lbl.parentWidget()
            par_ly = parent.layout() if parent else None
            # Only force word-wrap when inside a vertical layout or long prose description;
            # short inline field labels beside inputs/combos should stay readable on one line.
            if isinstance(par_ly, QVBoxLayout) or len(lbl.text()) > 48:
                lbl.setWordWrap(True)
        for cb in self.stack.findChildren(QComboBox):
            cb.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            cb.setMinimumContentsLength(14)
            cb.setMinimumWidth(0)
        for le in self.stack.findChildren(QLineEdit):
            le.setMinimumWidth(0)
        for btn in self.stack.findChildren(QPushButton):
            btn.setMinimumWidth(0)
        for frm in self.stack.findChildren(QFrame):
            frm.setMinimumWidth(0)

    @staticmethod
    def _card(layout: QVBoxLayout):
        card = QFrame()
        card.setObjectName('card')
        inside = QVBoxLayout(card)
        inside.setContentsMargins(16, 14, 16, 14)
        inside.setSpacing(10)
        layout.addWidget(card)
        return inside

    def _make_dashboard(self):
        """Spotify-inspired Home stage: filter chips, 2x4 quick tiles, green hero & reference shelf."""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 8, 8)
        layout.setSpacing(14)

        # Top pill filter row (Tudo / FLAC / Normais / Ref. FLAC)
        top = QHBoxLayout()
        top.setSpacing(6)
        self.home_chips = {}
        for key, label in [('all', 'Tudo'), ('flac', 'FLAC'), ('hq', 'Normais'), ('ref', 'Ref. FLAC')]:
            chip = QPushButton(label)
            chip.setObjectName('chip')
            chip.setCheckable(True)
            chip.setChecked(key == 'all')
            chip.clicked.connect(lambda _=False, k=key: self._filter_home_cards(k))
            self.home_chips[key] = chip
            top.addWidget(chip)
        top.addStretch()
        self.dashboard_updated = QLabel('Pronto')
        self.dashboard_updated.setObjectName('sub')
        top.addWidget(self.dashboard_updated)
        btn = QPushButton('↻ Atualizar')
        btn.setObjectName('chip')
        btn.clicked.connect(self.refresh_dashboard)
        top.addWidget(btn)
        layout.addLayout(top)

        # 4x2 Quick Access Grid (fits cleanly inside the center column without horizontal clipping)
        grid = QGridLayout()
        grid.setSpacing(8)
        tiles = [
            ('💎  TIDAL FLAC', 'Lossless 16/24-bit • requer Token TIDAL', 'flac', lambda: self._switch(TAB_DOWNLOADS)),
            ('🎧  Spotify HQ', 'Sem login • M4A / Opus / MP3 320k', 'hq', lambda: self._switch(TAB_DOWNLOADS)),
            ('📋  Playlist Ref.', 'Spotify → localizar FLACs + Lidarr', 'ref', lambda: self._switch(TAB_FLAC_REF)),
            ('↻   Sincronização', 'Atualizar playlists de referência FLAC', 'ref', lambda: self._switch(TAB_SYNC)),
            ('🎸  Bandcamp / YT', 'Download direto rápido (yt-dlp)', 'hq', lambda: self._switch(TAB_DOWNLOADS)),
            ('💿  Qobuz / Deezer', 'Via streamrip (se configurado)', 'flac', lambda: self._switch(TAB_DOWNLOADS)),
            ('♫   Biblioteca', 'Auditar FLACs, bits, kHz e capas', 'flac', lambda: self._switch(TAB_LIBRARY)),
            ('🔑  Token TIDAL', 'Conectar navegador ou colar token', 'flac', self.tidal_login),
        ]
        self.home_tile_buttons = []
        for idx, (caption, tip, grp, handler) in enumerate(tiles):
            tile = QPushButton(caption)
            tile.setObjectName('tile')
            tile.setMinimumWidth(0)
            tile.setToolTip(tip)
            tile.clicked.connect(handler)
            self.home_tile_buttons.append((tile, grp))
            grid.addWidget(tile, idx // 2, idx % 2)
        layout.addLayout(grid)

        # Green Hero Card (stacked inputs for clean breathing room)
        hero = QFrame()
        hero.setObjectName('hero')
        hl = QVBoxLayout(hero)
        hl.setContentsMargins(18, 16, 18, 16)
        hl.setSpacing(10)

        h_top = QHBoxLayout()
        h_title = QLabel('Baixar músicas em 1 clique — tudo autoconfigurado')
        h_title.setWordWrap(True)
        h_title.setMinimumWidth(0)
        h_title.setStyleSheet('font-size:16px;font-weight:800;color:#ffffff;')
        h_top.addWidget(h_title, stretch=1)
        self.home_tidal_badge = QLabel('TIDAL FLAC: verificando...')
        self.home_tidal_badge.setObjectName('pill')
        h_top.addWidget(self.home_tidal_badge)
        hl.addLayout(h_top)

        self.home_folder_badge = QLabel(
            f'Pasta base: {self.base}  •  Músicas/playlists vão soltas com capa + metadados em "DOWNLOAD FEITO DATA HORÁRIO"'
        )
        self.home_folder_badge.setStyleSheet('color:#d8f5e3; font-size:12px;')
        self.home_folder_badge.setWordWrap(True)
        hl.addWidget(self.home_folder_badge)

        lbl_dl = QLabel('<b>1. Baixar link direto</b> — FLAC (TIDAL/Qobuz/Deezer/Bandcamp) ou Normais HQ sem login (Spotify/YT/SoundCloud), tudo solto numa pasta única p/ celular:')
        lbl_dl.setWordWrap(True)
        hl.addWidget(lbl_dl)
        dl_row = QHBoxLayout()
        self.quick_playlist = QLineEdit()
        self.quick_playlist.setPlaceholderText('Cole link da playlist, álbum ou música...')
        self.quick_playlist.returnPressed.connect(self.download_quick_playlist)
        dl_row.addWidget(self.quick_playlist, stretch=1)
        flac_btn = QPushButton('⬇ Baixar agora')
        flac_btn.setObjectName('primary')
        flac_btn.clicked.connect(self.download_quick_playlist)
        dl_row.addWidget(flac_btn)
        hl.addLayout(dl_row)
        self.dashboard_direct_status = QLabel('Fila direta: nenhuma tarefa ativa')
        self.dashboard_direct_status.setStyleSheet('color:#d1fae5; font-size:11px;')
        hl.addWidget(self.dashboard_direct_status)

        lbl_ref = QLabel('<b>2. Playlist usada como referência FLAC</b> — Spotify (lê só nomes, reaproveita FLACs locais/Jellyfin e busca no Lidarr):')
        lbl_ref.setWordWrap(True)
        hl.addWidget(lbl_ref)
        ref_row = QHBoxLayout()
        self.ref_playlist_quick = QLineEdit()
        self.ref_playlist_quick.setPlaceholderText('Cole aqui o link da playlist Spotify de referência...')
        self.ref_playlist_quick.returnPressed.connect(self.find_flac_from_quick)
        ref_row.addWidget(self.ref_playlist_quick, stretch=1)
        paste = QPushButton('◇ Analisar FLAC')
        paste.clicked.connect(self.find_flac_from_quick)
        ref_row.addWidget(paste)
        add_sync = QPushButton('↻ Sincronizar')
        add_sync.clicked.connect(self.sync_from_dashboard)
        ref_row.addWidget(add_sync)
        hl.addLayout(ref_row)

        layout.addWidget(hero)

        # 2x2 Shelf: "Onde baixar cada formato"
        shelf_title = QLabel('Onde baixar cada formato')
        shelf_title.setStyleSheet('font-size:15px;font-weight:800;color:#ffffff;')
        layout.addWidget(shelf_title)
        shelf = QGridLayout()
        shelf.setSpacing(10)
        mix_cards = [
            ('TIDAL FLAC', 'Requer Token TIDAL • 16/24-bit Lossless', '#1d3b53', self.tidal_login),
            ('Spotify HQ', 'Sem login • M4A / Opus / MP3 320k', '#1b4332', lambda: self._switch(TAB_DOWNLOADS)),
            ('Bandcamp / YT', 'yt-dlp 4x fragmentos • Metadados + capa', '#4a2c1d', lambda: self._switch(TAB_DOWNLOADS)),
            ('Ref. → FLAC', 'Playlist como guia • Lidarr + Prowlarr', '#1f3a3d', lambda: self._switch(TAB_FLAC_REF)),
        ]
        for idx, (title_txt, sub_txt, bg_hex, action_fn) in enumerate(mix_cards):
            mcard = QFrame()
            mcard.setObjectName('card')
            mcard.setMinimumWidth(0)
            ml = QVBoxLayout(mcard)
            ml.setContentsMargins(10, 10, 10, 10)
            ml.setSpacing(6)
            art = QLabel(title_txt.split()[0])
            art.setAlignment(Qt.AlignCenter)
            art.setFixedHeight(48)
            art.setStyleSheet(f'background:{bg_hex}; border-radius:8px; font-size:14px; font-weight:800; color:#ffffff;')
            ml.addWidget(art)
            lbl_t = QLabel(title_txt)
            lbl_t.setStyleSheet('font-weight:700; color:#ffffff;')
            ml.addWidget(lbl_t)
            lbl_s = QLabel(sub_txt)
            lbl_s.setObjectName('sub')
            lbl_s.setWordWrap(True)
            ml.addWidget(lbl_s)
            open_b = QPushButton('Abrir')
            open_b.setObjectName('chip')
            open_b.setMinimumWidth(0)
            open_b.clicked.connect(action_fn)
            ml.addWidget(open_b)
            shelf.addWidget(mcard, idx // 2, idx % 2)
        layout.addLayout(shelf)

        services = QHBoxLayout()
        services.setSpacing(10)
        self.dashboard_services = {}
        for key, name in [('lidarr','LIDARR'), ('prowlarr','PROWLARR'), ('qbit','qBITTORRENT')]:
            frame = QFrame()
            frame.setObjectName('card')
            frame.setMinimumWidth(0)
            inner = QVBoxLayout(frame)
            inner.addWidget(QLabel(name))
            state = QLabel('Não verificado')
            state.setObjectName('statvalue')
            state.setStyleSheet('font-size:16px; font-weight:750; color:#98a5be')
            inner.addWidget(state)
            detail = QLabel('Configure na aba Configurações')
            detail.setObjectName('sub')
            detail.setWordWrap(True)
            inner.addWidget(detail)
            services.addWidget(frame, stretch=1)
            self.dashboard_services[key] = (state, detail)
        layout.addLayout(services)

        cards = QGridLayout()
        cards.setSpacing(10)
        self.dashboard_stats = {}
        stat_defs = [
            ('artists', 'Artistas'), ('albums', 'Álbuns'), ('missing', 'Álbuns sem faixas'),
            ('lidarr_queue', 'Fila Lidarr'), ('indexers', 'Indexadores'), ('qbit_active', 'Transferências'),
        ]
        for idx, (key, title) in enumerate(stat_defs):
            panel = QFrame()
            panel.setObjectName('card')
            panel.setMinimumWidth(0)
            inner = QVBoxLayout(panel)
            value = QLabel('—')
            value.setObjectName('statvalue')
            inner.addWidget(value)
            label = QLabel(title)
            label.setWordWrap(True)
            label.setObjectName('statlabel')
            inner.addWidget(label)
            cards.addWidget(panel, idx // 3, idx % 3)
            self.dashboard_stats[key] = value
        layout.addLayout(cards)

        controls = QHBoxLayout()
        controls.setSpacing(8)
        controls.addWidget(QLabel('Auto-atualizar servidores:'))
        self.dashboard_interval = QComboBox()
        for label, secs in [('Desativada',0),('30 segundos',30),('60 segundos',60),('2 minutos',120)]:
            self.dashboard_interval.addItem(label, secs)
        self.dashboard_interval.currentIndexChanged.connect(self._set_dashboard_interval)
        controls.addWidget(self.dashboard_interval)
        controls.addStretch()
        layout.addLayout(controls)

        header = QHBoxLayout()
        header.addWidget(QLabel('TRANSFERÊNCIAS EM ANDAMENTO'))
        header.addStretch()
        self.dashboard_speed = QLabel('—')
        self.dashboard_speed.setObjectName('sub')
        header.addWidget(self.dashboard_speed)
        layout.addLayout(header)
        self.dashboard_transfers = QTableWidget(0,4)
        self.dashboard_transfers.setHorizontalHeaderLabels(['Nome','Progresso','Velocidade','Estado'])
        self.dashboard_transfers.setAlternatingRowColors(True)
        self.dashboard_transfers.setEditTriggers(QTableWidget.NoEditTriggers)
        self.dashboard_transfers.verticalHeader().setVisible(False)
        self.dashboard_transfers.horizontalHeader().setSectionResizeMode(0,QHeaderView.Stretch)
        self.dashboard_transfers.setMinimumHeight(165)
        layout.addWidget(self.dashboard_transfers)

        layout.addWidget(QLabel('ÁLBUNS MONITORADOS SEM FAIXAS IMPORTADAS'))
        self.dashboard_missing = QTableWidget(0,3)
        self.dashboard_missing.setHorizontalHeaderLabels(['Álbum','Artista','Situação'])
        self.dashboard_missing.setAlternatingRowColors(True)
        self.dashboard_missing.setEditTriggers(QTableWidget.NoEditTriggers)
        self.dashboard_missing.verticalHeader().setVisible(False)
        self.dashboard_missing.horizontalHeader().setSectionResizeMode(0,QHeaderView.Stretch)
        self.dashboard_missing.horizontalHeader().setSectionResizeMode(1,QHeaderView.Stretch)
        self.dashboard_missing.setMinimumHeight(165)
        layout.addWidget(self.dashboard_missing)
        foot = QLabel('"Sem faixas" só é exibido quando o Lidarr fornece estatísticas suficientes. Não equivale a todas as músicas faltantes.')
        foot.setObjectName('sub')
        foot.setWordWrap(True)
        layout.addWidget(foot)
        scroll.setWidget(page)
        self.stack.addWidget(scroll)

    def _update_playlist_status(self):
        running = ('1 em execução' if self.active is not None else 'nenhuma ativa')
        summary = f'Fila: {running} • {len(self.queue)} aguardando'
        if hasattr(self, 'dashboard_direct_status'):
            self.dashboard_direct_status.setText(summary)
        if hasattr(self, 'right_queue_summary'):
            self.right_queue_summary.setText(summary)

    def _set_dashboard_interval(self, *_):
        # During construction dashboard_timer is created after widgets; keep configuration safe.
        if not hasattr(self, 'dashboard_timer'):
            return
        seconds = self.dashboard_interval.currentData()
        seconds = int(seconds) if seconds is not None else 60
        self.settings.setValue('dashboardInterval', seconds)
        self.dashboard_timer.stop()
        if seconds > 0:
            self.dashboard_timer.start(seconds * 1000)

    def refresh_dashboard(self):
        """Never query HTTP from the GUI thread or overlap refreshes."""
        if self.dashboard_busy or self.shutting_down:
            return
        clients = {}
        for name, getter in [('lidarr',self._lidarr_client),('prowlarr',self._prowlarr_client),('qbit',self._qbit_client)]:
            try:
                clients[name] = getter()
            except Exception:
                clients[name] = None
        self.dashboard_busy = True
        self.dashboard_updated.setText('Consultando serviços...')
        job = LidarrWorker(lambda: collect_dashboard(clients), self)
        self.lidarr_threads.add(job)
        self.dashboard_refresh_job = job
        def completed(data, error):
            self.dashboard_busy = False
            if error:
                self.dashboard_updated.setText('Erro: ' + str(error))
            else:
                self._render_dashboard(data)
        def cleanup():
            self.lidarr_threads.discard(job)
            self.dashboard_refresh_job = None
            job.deleteLater()
        job.done.connect(completed)
        job.finished.connect(cleanup)
        job.start()

    def _render_dashboard(self, data):
        stats = summarize(data)
        self.dashboard_updated.setText('Atualizado em ' + str(data.get('updated_at','—')))
        for key, label in self.dashboard_stats.items():
            value = stats.get(key)
            label.setText('—' if value is None else str(value))
        for key, (state, detail) in self.dashboard_services.items():
            item = data.get(key) or {}
            if item.get('online'):
                state.setText('● Online')
                state.setStyleSheet('font-size:17px;font-weight:750;color:#79e2b4')
                warnings = item.get('warnings') or []
                detail.setText(('v' + str(item.get('version') or '?')) + (' • dados parciais' if warnings else ' • Conectado'))
                detail.setToolTip('\n'.join(warnings))
            else:
                state.setText('● Offline' if item.get('configured') else '● Configurar')
                state.setStyleSheet('font-size:17px;font-weight:750;color:#d9a583')
                detail.setText(str(item.get('error') or 'Sem conexão'))
                detail.setToolTip(str(item.get('error') or ''))
        torrents = ((data.get('qbit') or {}).get('torrents') or [])
        summary = qbit_metrics(torrents)
        self.dashboard_speed.setText('Recebendo: ' + self._human_rate(summary['down_speed']))
        ongoing = [t for t in summary['torrents'] if float(t.get('progress') or 0) < 1.0]
        self.dashboard_transfers.setRowCount(0)
        for item in ongoing[:100]:
            row = self.dashboard_transfers.rowCount()
            self.dashboard_transfers.insertRow(row)
            for j, val in enumerate((str(item.get('name') or '—'), f"{float(item.get('progress') or 0)*100:.1f}%",
                self._human_rate(item.get('dlspeed') or 0), str(item.get('state') or '—'))):
                self.dashboard_transfers.setItem(row,j,QTableWidgetItem(val))
        lidarr = data.get('lidarr') or {}
        artist_names = {a.get('id'): a.get('artistName','') for a in (lidarr.get('artists') or [])}
        self.dashboard_missing.setRowCount(0)
        for album in missing_albums(lidarr.get('albums') or [])[:100]:
            row = self.dashboard_missing.rowCount()
            self.dashboard_missing.insertRow(row)
            name = (album.get('artist') or {}).get('artistName') or artist_names.get(album.get('artistId'),'—')
            for j,val in enumerate((str(album.get('title') or '—'),str(name),'0 faixas importadas')):
                self.dashboard_missing.setItem(row,j,QTableWidgetItem(val))

    @staticmethod
    def _human_rate(value):
        try:
            n = max(0,float(value))
        except (ValueError,TypeError):
            n = 0
        for unit in ('B/s','KiB/s','MiB/s','GiB/s'):
            if n < 1024 or unit=='GiB/s':
                return f'{n:.1f} {unit}'
            n /= 1024

    def download_quick_playlist(self):
        url = self.quick_playlist.text().strip()
        service, reason = identify_url(url)
        if not service:
            QMessageBox.warning(self, 'Link inválido', reason)
            return
        self.links.setPlainText(url)
        self._switch(TAB_DOWNLOADS)
        self.add_jobs()
        if not self.links.toPlainText().strip():
            self.quick_playlist.clear()

    def find_flac_from_quick(self):
        url = self.ref_playlist_quick.text().strip() or self.quick_playlist.text().strip()
        service, explanation = identify_url(url)
        if not service or not is_playlist_link(url):
            QMessageBox.warning(self, APP, explanation if not service else 'Informe o link de uma playlist válida (ex.: playlist do Spotify).')
            return
        self.flac_url.setText(url)
        self._switch(TAB_FLAC_REF)
        if service == 'Spotify':
            self.analyze_flac_playlist()
        else:
            self.flac_state.setText(f'Para playlists {service}, use a aba Downloads para baixar diretamente; o analisador por faixa usa metadados de playlist Spotify como referência.')

    def _make_downloads(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(11)

        guide = self._card(layout)
        guide_row = QHBoxLayout()
        flac_info = QLabel(
            '<b>FLAC Lossless:</b> cole link <b>TIDAL</b> (precisa conectar conta 1x), <b>Qobuz / Deezer</b> (streamrip) ou <b>Bandcamp</b>.'
        )
        flac_info.setWordWrap(True)
        norm_info = QLabel(
            '<b>Músicas normais (Alta Qualidade, sem login):</b> cole link <b>Spotify</b>, <b>YouTube Music</b> ou <b>SoundCloud</b>.'
        )
        norm_info.setWordWrap(True)
        guide_row.addWidget(flac_info, stretch=1)
        guide_row.addWidget(norm_info, stretch=1)
        guide.addLayout(guide_row)

        folder_row = QHBoxLayout()
        self.dl_folder_label = QLabel(f'Destino: {self.base}')
        self.dl_folder_label.setObjectName('sub')
        self.dl_folder_label.setWordWrap(True)
        folder_row.addWidget(self.dl_folder_label, stretch=1)
        folder_pick = QPushButton('Trocar pasta')
        folder_pick.clicked.connect(self.pick_download_folder)
        folder_row.addWidget(folder_pick)
        folder_open = QPushButton('Abrir pasta')
        folder_open.clicked.connect(self.open_folder)
        folder_row.addWidget(folder_open)
        guide.addLayout(folder_row)

        ready_bar = QHBoxLayout()
        self.dl_tidal_label = QLabel('TIDAL: verificando...')
        self.dl_tidal_label.setObjectName('pill')
        ready_bar.addWidget(self.dl_tidal_label)
        tidal_btn = QPushButton('Conectar / Token TIDAL')
        tidal_btn.clicked.connect(self.tidal_login)
        ready_bar.addWidget(tidal_btn)
        self.open_last_btn = QPushButton('Abrir último DOWNLOAD FEITO')
        self.open_last_btn.setEnabled(False)
        self.open_last_btn.clicked.connect(self.open_last_download_folder)
        ready_bar.addWidget(self.open_last_btn)
        ready_bar.addStretch()
        guide.addLayout(ready_bar)

        c = self._card(layout)
        c.addWidget(QLabel('Cole um ou mais links por linha (faixa, álbum ou playlist)'))
        self.links = QPlainTextEdit()
        self.links.setPlaceholderText(
            'https://tidal.com/playlist/...\n'
            'https://open.spotify.com/playlist/...\n'
            'https://music.youtube.com/playlist?list=...  |  https://artista.bandcamp.com/album/...'
        )
        self.links.setFixedHeight(78)
        c.addWidget(self.links)
        controls = QHBoxLayout()
        controls.addWidget(QLabel('Qualidade FLAC:'))
        self.quality = QComboBox()
        self.quality.addItem('FLAC Hi-Res: até 24-bit / 192 kHz (MAX, com fallback CD)', 'max')
        self.quality.addItem('FLAC CD: 16-bit / 44,1 kHz (HIGH; mais compatível)', 'high')
        self.quality.setCurrentIndex(int(self.settings.value('qualityIndex', 0)))
        controls.addWidget(self.quality, stretch=1)
        self.download_btn = QPushButton('⬇ Baixar agora')
        self.download_btn.setObjectName('primary')
        self.download_btn.clicked.connect(self.add_jobs)
        controls.addWidget(self.download_btn)
        c.addLayout(controls)
        spot_row = QHBoxLayout()
        spot_row.addWidget(QLabel('Qualidade Normais:'))
        self.spotify_quality = QComboBox()
        for key, (_, _, label) in SPOTIFY_QUALITIES.items():
            self.spotify_quality.addItem(label, key)
        saved_spot = str(self.settings.value('spotifyQuality', 'm4a_raw'))
        self.spotify_quality.setCurrentIndex(max(0, self.spotify_quality.findData(saved_spot)))
        self.spotify_quality.currentIndexChanged.connect(lambda: self.settings.setValue('spotifyQuality', self.spotify_quality.currentData()))
        spot_row.addWidget(self.spotify_quality, stretch=1)
        spot_row.addWidget(QLabel('Velocidade:'))
        self.download_threads = QComboBox()
        self.download_threads.addItem('Rápido (8 conexões)', 8)
        self.download_threads.addItem('Turbo (12 conexões)', 12)
        self.download_threads.addItem('Conservador (4 conexões)', 4)
        saved_threads = int(self.settings.value('downloadThreads', DEFAULT_THREADS))
        self.download_threads.setCurrentIndex(max(0, self.download_threads.findData(saved_threads)))
        self.download_threads.currentIndexChanged.connect(lambda: self.settings.setValue('downloadThreads', self.download_threads.currentData()))
        spot_row.addWidget(self.download_threads)
        c.addLayout(spot_row)
        format_row = QHBoxLayout()
        format_row.addWidget(QLabel('Critério:'))
        self.download_policy = QComboBox()
        self.download_policy.addItem('Automático: FLAC onde disponível / Alta Qualidade nas demais fontes', 'auto')
        self.download_policy.addItem('Somente fontes FLAC (TIDAL / Qobuz / Deezer)', 'flac')
        self.download_policy.setCurrentIndex(max(0,self.download_policy.findData(str(self.settings.value('downloadPolicy','auto')))))
        self.download_policy.currentIndexChanged.connect(lambda: self.settings.setValue('downloadPolicy',self.download_policy.currentData()))
        format_row.addWidget(self.download_policy,stretch=1)
        c.addLayout(format_row)

        self.flat_download_chk = QCheckBox(
            'Pasta única p/ celular (DOWNLOAD FEITO data/hora • músicas soltas)'
        )
        self.flat_download_chk.setToolTip(
            'Salva todas as músicas soltas em uma única pasta DOWNLOAD FEITO DD-MM-AAAA HH-MM-SS '
            'com metadados e capas embutidos para copiar tudo de uma vez para o celular.'
        )
        self.flat_download_chk.setChecked(self.settings.value('flatDownloadFolder', 'true') == 'true')
        self.flat_download_chk.toggled.connect(lambda checked: self.settings.setValue('flatDownloadFolder', 'true' if checked else 'false'))
        c.addWidget(self.flat_download_chk)

        q = self._card(layout)
        header = QHBoxLayout()
        header.addWidget(QLabel('Fila de downloads'))
        header.addStretch()
        self.cancel_btn = QPushButton('Cancelar tarefa')
        self.cancel_btn.clicked.connect(self.cancel)
        header.addWidget(self.cancel_btn)
        q.addLayout(header)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(['Origem', 'Link', 'Status'])
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        q.addWidget(self.table, stretch=1)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        q.addWidget(self.progress)
        q.addWidget(QLabel('Registro das operações'))
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(800)
        self.log.setFixedHeight(95)
        q.addWidget(self.log)
        self.stack.addWidget(page)

    def _make_lidarr(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(11)
        top = QHBoxLayout()
        title = QLabel('Lidarr  •  Central de biblioteca')
        title.setStyleSheet('font-size:17px; font-weight:700;')
        top.addWidget(title)
        top.addStretch()
        self.lidarr_state = QLabel('Desconectado')
        self.lidarr_state.setObjectName('pill')
        top.addWidget(self.lidarr_state)
        refresh = QPushButton('↻  Atualizar')
        refresh.setObjectName('primary')
        refresh.clicked.connect(self.load_lidarr)
        top.addWidget(refresh)
        layout.addLayout(top)

        metrics = QHBoxLayout()
        self.lidarr_metrics = {}
        for ident, label in [('artists', 'Artistas'), ('albums', 'Álbuns'), ('wanted', 'Álbuns sem arquivo'), ('queue', 'Fila Lidarr')]:
            tile = QFrame()
            tile.setObjectName('card')
            v = QVBoxLayout(tile)
            count = QLabel('—')
            count.setObjectName('statvalue')
            caption = QLabel(label)
            caption.setObjectName('statlabel')
            v.addWidget(count)
            v.addWidget(caption)
            metrics.addWidget(tile)
            self.lidarr_metrics[ident] = count
        layout.addLayout(metrics)

        actions = QHBoxLayout()
        self.filter_artists = QLineEdit()
        self.filter_artists.setPlaceholderText('Filtrar artistas ou álbuns...')
        self.filter_artists.textChanged.connect(self._lidarr_apply_filter)
        actions.addWidget(self.filter_artists, 1)
        open_lidarr = QPushButton('Abrir Lidarr')
        open_lidarr.clicked.connect(self.open_lidarr)
        actions.addWidget(open_lidarr)
        open_lists = QPushButton('Listas / Spotify ↗')
        open_lists.clicked.connect(self.open_lidarr_lists)
        actions.addWidget(open_lists)
        layout.addLayout(actions)

        notice = QLabel('O Lidarr gerencia álbuns e downloads de fontes configuradas no seu servidor. '
                        'Playlists Spotify são configuradas em Settings → Import Lists no Lidarr; '
                        'não são convertidas automaticamente em arquivos FLAC.')
        notice.setWordWrap(True)
        notice.setObjectName('sub')
        layout.addWidget(notice)

        from PySide6.QtWidgets import QTabWidget
        tabs = QTabWidget()
        tabs.setStyleSheet('''QTabWidget::pane{border:1px solid #32425c;border-radius:7px;}
            QTabBar::tab{background:#142339;padding:10px 17px;margin-right:4px;border-radius:5px;}
            QTabBar::tab:selected{background:#1a5665;color:#a5f5ee;}''')

        artist_page = QWidget()
        artist_layout = QVBoxLayout(artist_page)
        help_text = QLabel('Selecione um artista para ver seus álbuns. Selecione um álbum e clique em Buscar no Lidarr.')
        help_text.setWordWrap(True)
        help_text.setObjectName('sub')
        artist_layout.addWidget(help_text)
        self.artists_table = QTableWidget(0, 3)
        self._style_table(self.artists_table, ['Artista', 'Álbuns', 'Caminho'])
        self.artists_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.artists_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.artists_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.artists_table.itemSelectionChanged.connect(self._lidarr_apply_filter)
        artist_layout.addWidget(self.artists_table, 1)
        artist_layout.addWidget(QLabel('Álbuns do artista selecionado'))
        self.albums_table = QTableWidget(0, 4)
        self._style_table(self.albums_table, ['Álbum', 'Artista', 'Ano', 'Monitorado'])
        self.albums_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.albums_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        artist_layout.addWidget(self.albums_table, 1)
        album_actions = QHBoxLayout()
        search = QPushButton('⌕  Buscar álbum selecionado')
        search.setObjectName('primary')
        search.clicked.connect(self.search_lidarr_album)
        album_actions.addWidget(search)
        album_actions.addStretch()
        artist_layout.addLayout(album_actions)
        tabs.addTab(artist_page, 'Artistas e álbuns')

        queue_page = QWidget()
        queue_layout = QVBoxLayout(queue_page)
        queue_info = QLabel('Estado informado diretamente pela API do Lidarr. A fila só inclui itens em processamento no servidor.')
        queue_info.setWordWrap(True)
        queue_info.setObjectName('sub')
        queue_layout.addWidget(queue_info)
        self.lidarr_queue_table = QTableWidget(0, 4)
        self._style_table(self.lidarr_queue_table, ['Título', 'Qualidade', 'Progresso', 'Status'])
        self.lidarr_queue_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        queue_layout.addWidget(self.lidarr_queue_table, 1)
        tabs.addTab(queue_page, 'Fila de transferências')

        quality_page = QWidget()
        quality_layout = QVBoxLayout(quality_page)
        self.profile_label = QLabel('Conecte ao Lidarr para consultar os perfis de qualidade configurados.')
        self.profile_label.setWordWrap(True)
        self.profile_label.setObjectName('sub')
        quality_layout.addWidget(self.profile_label)
        self.profiles_table = QTableWidget(0, 2)
        self._style_table(self.profiles_table, ['Perfil', 'Ação de atualização'])
        self.profiles_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        quality_layout.addWidget(self.profiles_table)
        quality_layout.addWidget(QLabel('Para priorizar FLAC, configure um perfil de qualidade adequado diretamente no Lidarr.'))
        tabs.addTab(quality_page, 'Perfis de qualidade')

        lists_page = QWidget()
        lists_layout = QVBoxLayout(lists_page)
        lists_notice = QLabel('Veja as listas já cadastradas no Lidarr (inclusive Spotify, quando disponível). '
                              'Sincronizar uma lista solicita a importação de metadados/álbuns; '
                              'as músicas dependem das fontes e dos clientes configurados.')
        lists_notice.setWordWrap(True)
        lists_notice.setObjectName('sub')
        lists_layout.addWidget(lists_notice)
        self.import_lists_table = QTableWidget(0, 3)
        self._style_table(self.import_lists_table, ['Lista', 'Tipo', 'Ativa'])
        self.import_lists_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        lists_layout.addWidget(self.import_lists_table, 1)
        list_actions = QHBoxLayout()
        sync = QPushButton('↻  Sincronizar lista selecionada')
        sync.setObjectName('primary')
        sync.clicked.connect(self.sync_lidarr_list)
        list_actions.addWidget(sync)
        list_actions.addStretch()
        lists_layout.addLayout(list_actions)
        tabs.addTab(lists_page, 'Playlists / listas')
        layout.addWidget(tabs, 1)
        self.stack.addWidget(page)

    @staticmethod
    def _style_table(table: QTableWidget, headers):
        table.setColumnCount(len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().setVisible(False)
        table.setAlternatingRowColors(True)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        for i in range(len(headers)):
            table.horizontalHeader().setSectionResizeMode(i, QHeaderView.ResizeToContents)

    def _lidarr_client(self) -> LidarrClient:
        from keyring import get_password
        url = self.lidarr_url.text().strip()
        key = self.lidarr_key.text().strip()
        if not key:
            try:
                key = get_password(APP_ID, 'lidarr-api-key') or ''
            except Exception:
                key = ''
        return LidarrClient(url, key)

    def _thread_lidarr(self, callback, on_success, service='Lidarr'):
        """Keep threads owned by the window until they finish."""
        job = LidarrWorker(callback, self)
        self.lidarr_threads.add(job)

        def finished(result, error):
            if error:
                if service == 'Lidarr':
                    self.lidarr_state.setText('Falha na conexão')
                elif service == 'Prowlarr':
                    self.prowlarr_state.setText('Falha na conexão')
                elif service == 'qBittorrent':
                    self.qbit_state.setText('Falha na conexão')
                QMessageBox.warning(self, service, str(error))
            else:
                on_success(result)
        def cleanup():
            self.lidarr_threads.discard(job)
            job.deleteLater()

        job.done.connect(finished)
        job.finished.connect(cleanup)
        job.start()

    def load_lidarr(self):
        try:
            client = self._lidarr_client()
        except Exception as exc:
            QMessageBox.warning(self, 'Lidarr', str(exc))
            self._switch(TAB_SETTINGS)
            return
        self.lidarr_state.setText('Conectando...')
        self._thread_lidarr(client.snapshot, self._lidarr_render)

    @staticmethod
    def _safe_int(value):
        try:
            return int(value)
        except (ValueError, TypeError):
            return 0

    def _lidarr_render(self, data):
        status = data.get('status') or {}
        self.lidarr_state.setText('Conectado  •  v' + str(status.get('version', '?')))
        self.lidarr_artists = data.get('artists') or []
        self.lidarr_albums = data.get('albums') or []
        self.lidarr_queue = data.get('queue') or []
        self.lidarr_import_lists = data.get('lists') or []
        self.lidarr_metrics['artists'].setText(str(len(self.lidarr_artists)))
        self.lidarr_metrics['albums'].setText(str(len(self.lidarr_albums)))
        missing = sum(1 for a in self.lidarr_albums
                      if a.get('monitored') and 'trackFileCount' in (a.get('statistics') or {})
                      and (a.get('statistics') or {})['trackFileCount'] == 0)
        self.lidarr_metrics['wanted'].setText(str(missing))
        self.lidarr_metrics['queue'].setText(str(len(self.lidarr_queue)))
        self.profile_label.setText('Perfis configurados na instância do Lidarr:')
        self.profiles_table.setRowCount(0)
        for prof in (data.get('profiles') or []):
            r = self.profiles_table.rowCount()
            self.profiles_table.insertRow(r)
            self.profiles_table.setItem(r, 0, QTableWidgetItem(str(prof.get('name', '—'))))
            self.profiles_table.setItem(r, 1, QTableWidgetItem('Ativo para novos itens' if prof.get('upgradeAllowed') else 'Sem atualização automática'))
        self.lidarr_queue_table.setRowCount(0)
        for task in self.lidarr_queue:
            album = task.get('album') or {}
            artist = task.get('artist') or {}
            left = task.get('sizeleft') or 0
            size = task.get('size') or 0
            progress = f'{100 * (1-left/size):.0f}%' if size else '—'
            data_row = [str(task.get('title') or album.get('title') or artist.get('artistName') or '—'),
                        str(((task.get('quality') or {}).get('quality') or {}).get('name', '—')),
                        progress, str(task.get('status') or '—')]
            r = self.lidarr_queue_table.rowCount()
            self.lidarr_queue_table.insertRow(r)
            for c, value in enumerate(data_row):
                self.lidarr_queue_table.setItem(r, c, QTableWidgetItem(value))
        self.import_lists_table.setRowCount(0)
        for record in self.lidarr_import_lists:
            r = self.import_lists_table.rowCount()
            self.import_lists_table.insertRow(r)
            cells = [str(record.get('name') or '—'), str(record.get('implementation') or '—'),
                     'Sim' if record.get('enable') else 'Não']
            for c, label in enumerate(cells):
                item = QTableWidgetItem(label)
                item.setData(Qt.UserRole, record.get('id'))
                self.import_lists_table.setItem(r, c, item)
        self._lidarr_apply_filter()

    def sync_lidarr_list(self):
        chosen = self.import_lists_table.selectedItems()
        if not chosen:
            QMessageBox.information(self, 'Lidarr', 'Selecione uma lista de importação.')
            return
        identifier = self._safe_int(chosen[0].data(Qt.UserRole))
        try:
            client = self._lidarr_client()
            self.lidarr_state.setText('Sincronizando lista...')
            self._thread_lidarr(lambda: client.sync_import_list(identifier),
                lambda _: (self.lidarr_state.setText('Sincronização solicitada'),
                           QMessageBox.information(self, 'Lidarr', 'Sincronização enviada ao Lidarr. A inclusão de álbuns pode não ser imediata.')))
        except Exception as exc:
            QMessageBox.warning(self, 'Lidarr', str(exc))

    def _lidarr_apply_filter(self, *_):
        needle = self.filter_artists.text().casefold().strip()
        selected = self.artists_table.selectedItems()
        selected_id = None
        if selected:
            selected_id = selected[0].data(Qt.UserRole)
        if self.sender() is not self.artists_table:
            # On text filter changes show all matches instead of restricting by prior selection.
            selected_id = None
        self.artists_table.blockSignals(True)
        if self.sender() is not self.artists_table:
            self.artists_table.clearSelection()
        self.artists_table.setRowCount(0)
        artist_names = {a.get('id'): str(a.get('artistName', '—')) for a in self.lidarr_artists}
        for artist in self.lidarr_artists:
            name = str(artist.get('artistName', '—'))
            if needle and needle not in name.casefold():
                continue
            r = self.artists_table.rowCount()
            self.artists_table.insertRow(r)
            cells = [name, str((artist.get('statistics') or {}).get('albumCount', '—')), str(artist.get('path') or '—')]
            for c, val in enumerate(cells):
                cell = QTableWidgetItem(val)
                cell.setData(Qt.UserRole, artist.get('id'))
                self.artists_table.setItem(r, c, cell)
        self.artists_table.blockSignals(False)
        self.albums_table.setRowCount(0)
        for album in self.lidarr_albums:
            artist = artist_names.get(album.get('artistId'), (album.get('artist') or {}).get('artistName', '—'))
            title = str(album.get('title', '—'))
            if selected_id is not None:
                if album.get('artistId') != selected_id:
                    continue
            elif needle and needle not in title.casefold() and needle not in artist.casefold():
                continue
            r = self.albums_table.rowCount()
            self.albums_table.insertRow(r)
            for c, val in enumerate([title, artist, str(album.get('releaseDate', '—'))[:4],
                                     'Sim' if album.get('monitored') else 'Não']):
                cell = QTableWidgetItem(val)
                cell.setData(Qt.UserRole, album.get('id'))
                self.albums_table.setItem(r, c, cell)

    def search_lidarr_album(self):
        selected = self.albums_table.selectedItems()
        if not selected:
            QMessageBox.information(self, 'Lidarr', 'Selecione um álbum na tabela.')
            return
        album_id = self._safe_int(selected[0].data(Qt.UserRole))
        title = selected[0].text()
        confirm = QMessageBox.question(self, 'Buscar álbum no Lidarr',
                      f'Solicitar ao Lidarr busca pelo álbum "{title}"?\n\n'
                      'O Lidarr usará somente as fontes e os clientes já configurados na sua instância.',
                      QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if confirm != QMessageBox.Yes:
            return
        try:
            client = self._lidarr_client()
            self.lidarr_state.setText('Solicitando busca...')
            self._thread_lidarr(lambda: client.search_album(album_id),
                               lambda _: (self.lidarr_state.setText('Busca solicitada'),
                                          QMessageBox.information(self, 'Lidarr', 'Busca enviada ao Lidarr. Clique em Atualizar para acompanhar.')))
        except Exception as exc:
            QMessageBox.warning(self, 'Lidarr', str(exc))

    def open_lidarr(self):
        url = self.lidarr_url.text().strip()
        try:
            # Validate URL without ever appending an API key to browser URLs.
            from urllib.parse import urlsplit
            p = urlsplit(url)
            if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
                raise ValueError('URL inválida do Lidarr.')
            QDesktopServices.openUrl(QUrl(url))
        except Exception as exc:
            QMessageBox.warning(self, 'Lidarr', str(exc))

    def open_lidarr_lists(self):
        # Do not assume stable settings route between Lidarr versions.
        self.open_lidarr()
        QMessageBox.information(self, 'Listas Spotify no Lidarr',
                'Na interface do Lidarr, acesse Settings → Import Lists para configurar a importação do Spotify. '
                'A disponibilidade depende da versão do Lidarr e da configuração da conta.')

    def save_lidarr(self):
        from keyring import set_password
        url = self.lidarr_url.text().strip()
        key = self.lidarr_key.text().strip()
        try:
            if key:
                LidarrClient(url, key)
                set_password(APP_ID, 'lidarr-api-key', key)
                self.lidarr_key.clear()
                self.lidarr_key.setPlaceholderText('API Key guardada no cofre de credenciais do sistema')
            else:
                # Allow saving just the base URL; checking connectivity validates the key.
                p = urlsplit(url)
                if p.scheme not in ('http', 'https') or not p.hostname:
                    raise ValueError('Informe a URL do Lidarr.')
            self.settings.setValue('lidarrUrl', url)
            self.lidarr_state.setText('Configuração salva')
            QMessageBox.information(self, 'Lidarr', 'Configuração salva. A API Key, quando fornecida, fica no gerenciador de credenciais do sistema.')
        except Exception as exc:
            QMessageBox.warning(self, 'Lidarr', 'Não foi possível salvar: ' + str(exc))

    def test_lidarr(self):
        try:
            client = self._lidarr_client()
            self.lidarr_state.setText('Testando conexão...')
            def show_status(data):
                self.lidarr_state.setText('Conectado')
                QMessageBox.information(self, 'Lidarr',
                    'Conexão realizada!\nVersão: ' + str(data.get('version', '?')))
            self._thread_lidarr(client.health, show_status)
        except Exception as exc:
            QMessageBox.warning(self, 'Lidarr', str(exc))

    # ---------------------- Prowlarr ----------------------
    def _prowlarr_client(self) -> ProwlarrClient:
        from keyring import get_password
        key = self.prowlarr_key.text().strip() or (get_password(APP_ID, 'prowlarr-api-key') or '')
        return ProwlarrClient(self.prowlarr_url.text().strip(), key)

    def _make_prowlarr(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        row = QHBoxLayout()
        title = QLabel('Prowlarr  •  Gerenciamento de indexadores')
        title.setStyleSheet('font-size:17px; font-weight:700;')
        row.addWidget(title)
        row.addStretch()
        self.prowlarr_state = QLabel('Desconectado')
        self.prowlarr_state.setObjectName('pill')
        row.addWidget(self.prowlarr_state)
        refresh = QPushButton('↻ Atualizar')
        refresh.setObjectName('primary')
        refresh.clicked.connect(self.load_prowlarr)
        row.addWidget(refresh)
        layout.addLayout(row)
        counts = QHBoxLayout()
        self.prowlarr_counts = {}
        for key, label in [('indexers', 'Indexadores'), ('apps', 'Aplicativos'), ('warnings', 'Avisos')]:
            tile = QFrame()
            tile.setObjectName('card')
            v = QVBoxLayout(tile)
            val = QLabel('—')
            val.setObjectName('statvalue')
            v.addWidget(val)
            caption = QLabel(label)
            caption.setObjectName('statlabel')
            v.addWidget(caption)
            counts.addWidget(tile)
            self.prowlarr_counts[key] = val
        layout.addLayout(counts)
        hint = QLabel('Configure fontes autorizadas no Prowlarr → Settings → Indexers. Em Settings → Apps, adicione o Lidarr e sincronize os indexadores. O Prowlarr não armazena músicas nem é um cliente BitTorrent.')
        hint.setWordWrap(True)
        hint.setObjectName('sub')
        layout.addWidget(hint)
        buttons = QGridLayout()
        buttons.setSpacing(8)
        sync = QPushButton('↻ Sincronizar indexadores com apps')
        sync.setObjectName('primary')
        sync.clicked.connect(self.sync_prowlarr)
        buttons.addWidget(sync, 0, 0, 1, 2)
        connect_lidarr = QPushButton('Vincular Lidarr')
        connect_lidarr.clicked.connect(self.connect_prowlarr_lidarr)
        buttons.addWidget(connect_lidarr, 1, 0)
        test = QPushButton('Abrir Prowlarr ↗')
        test.clicked.connect(lambda: self._open_service(self.prowlarr_url.text(), 'Prowlarr'))
        buttons.addWidget(test, 1, 1)
        layout.addLayout(buttons)
        from PySide6.QtWidgets import QTabWidget
        tabs = QTabWidget()
        self.prowlarr_indexers = QTableWidget(0, 4)
        self._style_table(self.prowlarr_indexers, ['Indexer', 'Protocolo', 'Habilitado', 'Saúde'])
        self.prowlarr_indexers.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        tabs.addTab(self.prowlarr_indexers, 'Indexadores')
        self.prowlarr_apps = QTableWidget(0, 3)
        self._style_table(self.prowlarr_apps, ['Aplicativo', 'Tipo', 'Sincronização'])
        self.prowlarr_apps.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        tabs.addTab(self.prowlarr_apps, 'Apps conectados')
        self.prowlarr_alerts = QTableWidget(0, 2)
        self._style_table(self.prowlarr_alerts, ['Origem', 'Aviso'])
        self.prowlarr_alerts.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        tabs.addTab(self.prowlarr_alerts, 'Alertas')
        layout.addWidget(tabs, 1)
        self.stack.addWidget(page)

    def load_prowlarr(self):
        try:
            client = self._prowlarr_client()
            self.prowlarr_state.setText('Conectando...')
            self._thread_lidarr(client.snapshot, self._render_prowlarr, 'Prowlarr')
        except Exception as exc:
            QMessageBox.warning(self, 'Prowlarr', str(exc))
            self._switch(TAB_SETTINGS)

    def _render_prowlarr(self, data):
        status = data.get('status') or {}
        indexers = data.get('indexers') or []
        apps = data.get('applications') or []
        alerts = data.get('health') or []
        degraded = {x.get('indexerId'): x for x in (data.get('indexer_status') or [])}
        self.prowlarr_state.setText('Conectado  •  v' + str(status.get('version', '?')))
        self.prowlarr_counts['indexers'].setText(str(len(indexers)))
        self.prowlarr_counts['apps'].setText(str(len(apps)))
        self.prowlarr_counts['warnings'].setText(str(len(alerts)))
        self.prowlarr_indexers.setRowCount(0)
        for obj in indexers:
            record = degraded.get(obj.get('id')) or {}
            healthy = 'Com avisos' if record.get('disabledTill') or record.get('mostRecentFailure') else '—'
            vals = [str(obj.get('name') or '—'), str(obj.get('protocol') or '—'),
                    'Sim' if obj.get('enable') else 'Não', healthy]
            self._fill_row(self.prowlarr_indexers, vals)
        self.prowlarr_apps.setRowCount(0)
        for obj in apps:
            self._fill_row(self.prowlarr_apps,
                           [str(obj.get('name') or '—'), str(obj.get('implementation') or '—'),
                            str(obj.get('syncLevel') or '—')])
        self.prowlarr_alerts.setRowCount(0)
        for obj in alerts:
            self._fill_row(self.prowlarr_alerts,
                           [str(obj.get('source') or obj.get('type') or 'Prowlarr'),
                            str(obj.get('message') or '—')])

    def sync_prowlarr(self):
        try:
            client = self._prowlarr_client()
            answer = QMessageBox.question(self, 'Sincronizar indexadores',
                    'Enviar os indexadores do Prowlarr para os aplicativos cadastrados, inclusive Lidarr?\n\nSomente indexadores compatíveis são sincronizados.',
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
            self.prowlarr_state.setText('Sincronizando...')
            self._thread_lidarr(client.sync_indexers,
                    lambda _: (self.prowlarr_state.setText('Sincronização solicitada'),
                    QMessageBox.information(self, 'Prowlarr', 'Comando de sincronização aceito. Atualize o Lidarr para acompanhar.')), 'Prowlarr')
        except Exception as exc:
            QMessageBox.warning(self, 'Prowlarr', str(exc))

    def connect_prowlarr_lidarr(self):
        from keyring import get_password
        try:
            prowlarr = self._prowlarr_client()
            lidarr = self._lidarr_client()
            answer = QMessageBox.question(self, 'Conectar Prowlarr ao Lidarr',
                 'Cadastrar o Lidarr no Prowlarr com sincronização completa?\n\nIsso adiciona indexadores COMPATÍVEIS cadastrados no Prowlarr ao Lidarr. Verifique os endereços nos ajustes primeiro.',
                 QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
            self.prowlarr_state.setText('Vinculando Lidarr...')
            self._thread_lidarr(lambda: prowlarr.register_lidarr(lidarr.base_url, lidarr.api_key),
                  lambda _: (self.prowlarr_state.setText('Lidarr vinculado'), self.load_prowlarr(),
                      QMessageBox.information(self, 'Prowlarr', 'Lidarr cadastrado no Prowlarr. A sincronização agora é gerenciada pelo Prowlarr.')), 'Prowlarr')
        except Exception as exc:
            QMessageBox.warning(self, 'Prowlarr', str(exc))

    def save_prowlarr(self):
        from keyring import set_password
        try:
            url = validate_server_url(self.prowlarr_url.text(), 'Prowlarr')
            key = self.prowlarr_key.text().strip()
            if key:
                ProwlarrClient(url, key)
                set_password(APP_ID, 'prowlarr-api-key', key)
                self.prowlarr_key.clear()
            self.settings.setValue('prowlarrUrl', url)
            QMessageBox.information(self, 'Prowlarr', 'URL salva. A API Key foi guardada no cofre, caso informada.')
        except Exception as exc:
            QMessageBox.warning(self, 'Prowlarr', str(exc))

    def test_prowlarr(self):
        try:
            self.prowlarr_state.setText('Testando...')
            self._thread_lidarr(self._prowlarr_client().status,
                  lambda status: (self.prowlarr_state.setText('Conectado'),
                      QMessageBox.information(self, 'Prowlarr', 'Conectado à versão ' + str(status.get('version', '?')))), 'Prowlarr')
        except Exception as exc:
            QMessageBox.warning(self, 'Prowlarr', str(exc))

    # ---------------------- qBittorrent ----------------------
    def _qbit_client(self) -> QBittorrentClient:
        from keyring import get_password
        pwd = self.qbit_password.text() or (get_password(APP_ID, 'qbit-webui-password') or '')
        return QBittorrentClient(self.qbit_url.text(), self.qbit_user.text(), pwd)

    def _make_qbit(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(11)
        top = QHBoxLayout()
        label = QLabel('qBittorrent  •  Transferências')
        label.setStyleSheet('font-size:17px; font-weight:700;')
        top.addWidget(label)
        top.addStretch()
        self.qbit_state = QLabel('Desconectado')
        self.qbit_state.setObjectName('pill')
        top.addWidget(self.qbit_state)
        refresh = QPushButton('↻ Atualizar')
        refresh.clicked.connect(self.load_qbit)
        refresh.setObjectName('primary')
        top.addWidget(refresh)
        layout.addLayout(top)
        self.qbit_info = QLabel('Conecte-se à WebUI para acompanhar torrents do Lidarr, incluindo progresso, tamanho, estado e categoria.')
        self.qbit_info.setObjectName('sub')
        self.qbit_info.setWordWrap(True)
        layout.addWidget(self.qbit_info)
        searchrow = QHBoxLayout()
        self.qbit_filter = QLineEdit()
        self.qbit_filter.setPlaceholderText('Filtrar transferências por nome ou categoria...')
        self.qbit_filter.textChanged.connect(self._render_qbit_rows)
        searchrow.addWidget(self.qbit_filter)
        open_btn = QPushButton('Abrir WebUI ↗')
        open_btn.clicked.connect(lambda: self._open_service(self.qbit_url.text(), 'qBittorrent'))
        searchrow.addWidget(open_btn)
        layout.addLayout(searchrow)
        self.qbit_table = QTableWidget(0, 6)
        self._style_table(self.qbit_table, ['Nome', 'Progresso', 'Tamanho', 'Velocidade ↓', 'Categoria', 'Estado'])
        self.qbit_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.qbit_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeToContents)
        layout.addWidget(self.qbit_table, 1)
        actions = QHBoxLayout()
        for text, command in [('⏸ Pausar', 'pause'), ('▶ Retomar', 'resume'), ('↻ Verificar', 'recheck')]:
            btn = QPushButton(text)
            btn.clicked.connect(lambda checked=False, name=command: self.control_qbit(name))
            actions.addWidget(btn)
        layout.addLayout(actions)
        panel = self._card(layout)
        panel.addWidget(QLabel('Adicionar torrent manualmente (somente conteúdo autorizado)'))
        addrow = QHBoxLayout()
        self.qbit_link = QLineEdit()
        self.qbit_link.setPlaceholderText('magnet:?xt=urn:btih:...  ou  https://.../arquivo.torrent')
        addrow.addWidget(self.qbit_link, 1)
        self.qbit_cat = QComboBox()
        self.qbit_cat.setEditable(True)
        self.qbit_cat.addItem('music')
        addrow.addWidget(self.qbit_cat)
        panel.addLayout(addrow)
        buttons = QGridLayout()
        buttons.setSpacing(8)
        add = QPushButton('Adicionar link')
        add.setObjectName('primary')
        add.clicked.connect(self.add_qbit_link)
        buttons.addWidget(add, 0, 0)
        add_file = QPushButton('Abrir .torrent...')
        add_file.clicked.connect(self.add_qbit_file)
        buttons.addWidget(add_file, 0, 1)
        new_cat = QPushButton('Criar categoria')
        new_cat.clicked.connect(self.create_qbit_category)
        buttons.addWidget(new_cat, 0, 2)
        panel.addLayout(buttons)
        note = QLabel('Downloads iniciados pelo Lidarr devem ser enviados pelo próprio Lidarr para o qBittorrent, com categoria e importação configuradas no Lidarr. Adições manuais podem não ser importadas automaticamente.')
        note.setWordWrap(True)
        note.setObjectName('sub')
        panel.addWidget(note)
        connect = QPushButton('Vincular qBittorrent ao Lidarr (categoria lidarr)')
        connect.clicked.connect(self.connect_qbit_lidarr)
        panel.addWidget(connect)
        self.stack.addWidget(page)

    @staticmethod
    def _fill_row(table, vals, data=None):
        r = table.rowCount()
        table.insertRow(r)
        for col, value in enumerate(vals):
            cell = QTableWidgetItem(str(value))
            if data is not None:
                cell.setData(Qt.UserRole, data)
            table.setItem(r, col, cell)

    @staticmethod
    def _size_display(value):
        val = float(value or 0)
        for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
            if val < 1024 or unit == 'TB':
                return f'{val:.1f} {unit}'
            val /= 1024

    def load_qbit(self):
        try:
            client = self._qbit_client()
            self.qbit_state.setText('Conectando...')
            self._thread_lidarr(client.snapshot, self._render_qbit, 'qBittorrent')
        except Exception as exc:
            QMessageBox.warning(self, 'qBittorrent', str(exc))
            self._switch(TAB_SETTINGS)

    def _render_qbit(self, data):
        self.qbit_rows = data.get('torrents') or []
        self.qbit_state.setText('Conectado  •  ' + str(data.get('version', '?')))
        active = sum(1 for t in self.qbit_rows if t.get('state') in ('downloading', 'forcedDL', 'metaDL'))
        done = sum(1 for t in self.qbit_rows if float(t.get('progress') or 0) >= 1)
        self.qbit_info.setText(f'{len(self.qbit_rows)} torrents  •  {active} baixando  •  {done} completos. Última consulta manual; clique em Atualizar.')
        present = self.qbit_cat.currentText()
        self.qbit_cat.clear()
        categories = list((data.get('categories') or {}).keys())
        self.qbit_cat.addItems(categories)
        if present:
            self.qbit_cat.setCurrentText(present)
        elif 'music' in categories:
            self.qbit_cat.setCurrentText('music')
        self._render_qbit_rows()

    def _render_qbit_rows(self, *_):
        text = self.qbit_filter.text().casefold().strip()
        self.qbit_table.setRowCount(0)
        for obj in self.qbit_rows:
            name = str(obj.get('name') or '—')
            category = str(obj.get('category') or '—')
            if text and text not in name.casefold() and text not in category.casefold():
                continue
            percent = max(0, min(100, round(float(obj.get('progress') or 0) * 100)))
            fields = [name, f'{percent}%', self._size_display(obj.get('size')),
                      self._size_display(obj.get('dlspeed')) + '/s', category, str(obj.get('state') or '—')]
            self._fill_row(self.qbit_table, fields, obj.get('hash'))

    def _qbit_selected(self):
        row = self.qbit_table.currentRow()
        if row < 0 or not self.qbit_table.item(row, 0):
            raise QBittorrentError('Selecione uma transferência na tabela.')
        return str(self.qbit_table.item(row, 0).data(Qt.UserRole) or '')

    def control_qbit(self, action):
        try:
            h = self._qbit_selected()
            client = self._qbit_client()
            self.qbit_state.setText('Enviando comando...')
            self._thread_lidarr(lambda: client.control(action, h),
                   lambda _: self.load_qbit(), 'qBittorrent')
        except Exception as exc:
            QMessageBox.warning(self, 'qBittorrent', str(exc))

    def _qbit_add(self, link='', file_path=None):
        try:
            client = self._qbit_client()
            category = self.qbit_cat.currentText().strip()
            confirm = QMessageBox.question(self, 'Adicionar download',
                        'Adicionar este torrent ao qBittorrent? Use somente material cujo compartilhamento ou download seja autorizado.\n\nCategoria: ' + (category or '(nenhuma)'),
                        QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if confirm != QMessageBox.Yes:
                return
            self.qbit_state.setText('Adicionando...')
            self._thread_lidarr(lambda: client.add_torrent(link, category, file_path),
                       lambda _: (self.qbit_link.clear(), self.load_qbit()), 'qBittorrent')
        except Exception as exc:
            QMessageBox.warning(self, 'qBittorrent', str(exc))

    def add_qbit_link(self):
        if not self.qbit_link.text().strip():
            QMessageBox.information(self, 'qBittorrent', 'Informe o link magnet ou .torrent.')
            return
        self._qbit_add(self.qbit_link.text().strip())

    def add_qbit_file(self):
        path, _ = QFileDialog.getOpenFileName(self, 'Adicionar torrent autorizado', str(Path.home()), 'Torrents (*.torrent)')
        if path:
            self._qbit_add(file_path=Path(path))

    def create_qbit_category(self):
        try:
            name = self.qbit_cat.currentText().strip()
            if not name:
                raise QBittorrentError('Informe o nome da categoria.')
            client = self._qbit_client()
            self._thread_lidarr(lambda: client.create_category(name),
                    lambda _: self.load_qbit(), 'qBittorrent')
        except Exception as exc:
            QMessageBox.warning(self, 'qBittorrent', str(exc))

    def _open_service(self, url, name):
        try:
            clean = validate_server_url(url, name)
            QDesktopServices.openUrl(QUrl(clean))
        except Exception as exc:
            QMessageBox.warning(self, name, str(exc))

    def connect_qbit_lidarr(self):
        try:
            qclient = self._qbit_client()
            lidarr = self._lidarr_client()
            answer = QMessageBox.question(self, 'Conectar qBittorrent ao Lidarr',
                  'Cadastrar o qBittorrent como cliente de download do Lidarr?\n\nSerá criada a categoria "lidarr" no qBittorrent se necessário. O Lidarr organizará apenas os downloads que ele próprio enviar.',
                  QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
            self.qbit_state.setText('Vinculando Lidarr...')
            def register():
                if 'lidarr' not in qclient.categories():
                    qclient.create_category('lidarr')
                return lidarr.register_qbittorrent(qclient.base_url, qclient.username, qclient.password, 'lidarr')
            self._thread_lidarr(register,
                 lambda _: (self.qbit_state.setText('Lidarr vinculado'), self.load_qbit(),
                      QMessageBox.information(self, 'qBittorrent', 'Cliente cadastrado no Lidarr. Revise Download Clients e Root Folders no Lidarr.')), 'qBittorrent')
        except Exception as exc:
            QMessageBox.warning(self, 'qBittorrent', str(exc))

    def save_qbit(self):
        from keyring import set_password
        try:
            url = validate_server_url(self.qbit_url.text(), 'qBittorrent')
            user = self.qbit_user.text().strip()
            pwd = self.qbit_password.text()
            if not user:
                raise QBittorrentError('Informe o usuário da WebUI.')
            if pwd:
                set_password(APP_ID, 'qbit-webui-password', pwd)
                self.qbit_password.clear()
            self.settings.setValue('qbitUrl', url)
            self.settings.setValue('qbitUser', user)
            QMessageBox.information(self, 'qBittorrent', 'Configurações salvas. Senha guardada no cofre, caso informada.')
        except Exception as exc:
            QMessageBox.warning(self, 'qBittorrent', str(exc))

    def test_qbit(self):
        try:
            self.qbit_state.setText('Testando...')
            self._thread_lidarr(self._qbit_client().version,
                    lambda ver: (self.qbit_state.setText('Conectado'),
                        QMessageBox.information(self, 'qBittorrent', 'Conexão realizada: ' + str(ver))), 'qBittorrent')
        except Exception as exc:
            QMessageBox.warning(self, 'qBittorrent', str(exc))

    def _make_library(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        hint = QLabel('Auditoria local: detecta FLAC e informa bits, frequência, tags e presença de capa incorporada.')
        hint.setObjectName('sub')
        hint.setWordWrap(True)
        layout.addWidget(hint)
        bar = QHBoxLayout()
        scan = QPushButton('Analisar biblioteca')
        scan.setObjectName('primary')
        scan.clicked.connect(self.scan_library)
        bar.addWidget(scan)
        folder = QPushButton('Abrir pasta')
        folder.clicked.connect(self.open_folder)
        bar.addWidget(folder)
        export = QPushButton('Exportar CSV')
        export.clicked.connect(self.export_csv)
        bar.addWidget(export)
        bar.addStretch()
        layout.addLayout(bar)
        self.summary = QLabel('Nenhuma análise realizada.')
        layout.addWidget(self.summary)
        self.library_filter = QLineEdit()
        self.library_filter.setPlaceholderText('Filtrar por título, formato, pasta ou qualidade...')
        self.library_filter.textChanged.connect(self.filter_library)
        layout.addWidget(self.library_filter)
        results_area = QHBoxLayout()
        self.files_table = QTableWidget(0, 5)
        self.files_table.setHorizontalHeaderLabels(['Título', 'Formato', 'Qualidade detectada', 'Capa', 'Arquivo'])
        self.files_table.verticalHeader().setVisible(False)
        self.files_table.setAlternatingRowColors(True)
        self.files_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.files_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.files_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.files_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.files_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.files_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        self.files_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.files_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.files_table.itemSelectionChanged.connect(self.show_file_details)
        results_area.addWidget(self.files_table, 1)
        details_frame = QFrame()
        details_frame.setObjectName('card')
        details_frame.setFixedWidth(225)
        details_layout = QVBoxLayout(details_frame)
        self.album_cover = QLabel('♪')
        self.album_cover.setFixedSize(196, 196)
        self.album_cover.setAlignment(Qt.AlignCenter)
        self.album_cover.setStyleSheet('background:#1c3141;color:#61d3c5;font-size:60px;border-radius:9px;')
        details_layout.addWidget(self.album_cover)
        details_layout.addWidget(QLabel('Detalhes da faixa'))
        self.file_details = QLabel('Escolha uma música na biblioteca. Aqui você verá capa, tags e qualidade.')
        self.file_details.setObjectName('sub')
        self.file_details.setWordWrap(True)
        details_layout.addWidget(self.file_details)
        details_layout.addStretch()
        results_area.addWidget(details_frame)
        layout.addLayout(results_area, stretch=1)
        self.stack.addWidget(page)

    def filter_library(self, *_):
        needle = self.library_filter.text().strip().casefold()
        for r in range(self.files_table.rowCount()):
            values = [self.files_table.item(r, c).text().casefold()
                      for c in range(self.files_table.columnCount())
                      if self.files_table.item(r, c)]
            self.files_table.setRowHidden(r, bool(needle and not any(needle in v for v in values)))

    def show_file_details(self):
        items = self.files_table.selectedItems()
        if not items:
            return
        row = items[0].row()
        item = self.files_table.item(row, 4)
        if not item:
            return
        path = Path(item.text())
        title = self.files_table.item(row, 0).text()
        fmt = self.files_table.item(row, 1).text()
        quality = self.files_table.item(row, 2).text()
        artist = '—'
        album = '—'
        cover_bytes = None
        try:
            from mutagen import File as MusicFile
            tagged = MusicFile(path, easy=True)
            if tagged:
                artist = str((tagged.get('artist') or ['—'])[0])
                album = str((tagged.get('album') or ['—'])[0])
            if path.suffix.lower() == '.flac':
                from mutagen.flac import FLAC
                f = FLAC(path)
                if f.pictures:
                    cover_bytes = f.pictures[0].data
            elif path.suffix.lower() == '.mp3':
                from mutagen.id3 import ID3
                for tag in ID3(path).values():
                    if getattr(tag, 'FrameID', '') == 'APIC':
                        cover_bytes = tag.data
                        break
            elif path.suffix.lower() == '.m4a':
                from mutagen.mp4 import MP4
                covers = MP4(path).tags.get('covr', [])
                if covers:
                    cover_bytes = bytes(covers[0])
            if not cover_bytes:
                for cover_name in ('cover.jpg', 'cover.png', 'folder.jpg', 'folder.png'):
                    candidate = path.parent / cover_name
                    if candidate.is_file() and candidate.stat().st_size < 15_000_000:
                        cover_bytes = candidate.read_bytes()
                        break
        except Exception:
            pass
        self.album_cover.setPixmap(QPixmap())
        self.album_cover.setText('♪')
        if hasattr(self, 'right_cover'):
            self.right_cover.setPixmap(QPixmap())
            self.right_cover.setText('♫')
        if cover_bytes and len(cover_bytes) < 15_000_000:
            pix = QPixmap()
            if pix.loadFromData(cover_bytes):
                self.album_cover.setText('')
                self.album_cover.setPixmap(pix.scaled(196, 196, Qt.KeepAspectRatio, Qt.SmoothTransformation))
                if hasattr(self, 'right_cover'):
                    self.right_cover.setText('')
                    self.right_cover.setPixmap(pix.scaled(256, 200, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        self.file_details.setText(f'{title}\n\nArtista: {artist}\nÁlbum: {album}\n\nFormato: {fmt}\nQualidade: {quality}\n\n{path.name}')
        if hasattr(self, 'right_track_title'):
            self.right_track_title.setText(title)
            self.right_track_meta.setText(f'{artist} • {album}\n{fmt} ({quality})')
        if hasattr(self, 'bottom_title'):
            self.bottom_title.setText(f'{title} — {artist}')
            self.bottom_sub.setText(f'{fmt} • {quality}')

    def _make_settings(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(13)
        box = self._card(layout)
        box.addWidget(QLabel('Destino dos arquivos'))
        out = QHBoxLayout()
        self.path_box = QLineEdit(str(self.base))
        out.addWidget(self.path_box, stretch=1)
        browse = QPushButton('Escolher...')
        browse.clicked.connect(self.select_folder)
        out.addWidget(browse)
        box.addLayout(out)
        self.covers = QCheckBox('Incorporar capa no FLAC + cover.jpg (TIDAL)')
        self.covers.setChecked(self.settings.value('covers', 'true') == 'true')
        box.addWidget(self.covers)
        save = QPushButton('Salvar configurações')
        save.setObjectName('primary')
        save.clicked.connect(self.save_settings)
        box.addWidget(save)
        acc = self._card(layout)
        acc.addWidget(QLabel('Contas e ferramentas'))
        login = QPushButton('Configurar Token / Conta TIDAL (FLAC)')
        login.clicked.connect(self.tidal_login)
        acc.addWidget(login)
        test = QPushButton('Verificar dependências instaladas')
        test.clicked.connect(self._refresh_deps)
        acc.addWidget(test)
        text = QLabel(
            '• TIDAL (FLAC): login via tiddl em pasta isolada (%APPDATA%/MusicLibraryManager/tiddl). Necessário apenas para links TIDAL.\n'
            '• Spotify / YouTube Music / SoundCloud / Bandcamp: autoconfigurados — não precisam de login.\n'
            '• Qobuz / Deezer (FLAC extra): suportados automaticamente caso streamrip (rip) esteja instalado e configurado.\n\n'
            'As assinaturas dos serviços não autorizam automaticamente exportar arquivos; respeite os termos e as licenças aplicáveis.'
        )
        text.setObjectName('sub')
        text.setWordWrap(True)
        acc.addWidget(text)
        lid = self._card(layout)
        lid.addWidget(QLabel('Lidarr  •  Conexão com servidor'))
        lid.addWidget(QLabel('URL local ou na rede (Lidarr deve estar instalado e em execução)'))
        self.lidarr_url = QLineEdit(str(self.settings.value('lidarrUrl', 'http://localhost:8686')))
        self.lidarr_url.setPlaceholderText('http://localhost:8686')
        lid.addWidget(self.lidarr_url)
        lid.addWidget(QLabel('API Key  •  Lidarr → Settings → General → Security'))
        self.lidarr_key = QLineEdit()
        self.lidarr_key.setEchoMode(QLineEdit.Password)
        self.lidarr_key.setPlaceholderText('Cole sua API Key; ela não fica visível na tela')
        lid.addWidget(self.lidarr_key)
        row = QHBoxLayout()
        save_lidarr_btn = QPushButton('Salvar Lidarr')
        save_lidarr_btn.setObjectName('primary')
        save_lidarr_btn.clicked.connect(self.save_lidarr)
        row.addWidget(save_lidarr_btn)
        test_lidarr_btn = QPushButton('Testar conexão')
        test_lidarr_btn.clicked.connect(self.test_lidarr)
        row.addWidget(test_lidarr_btn)
        lid.addLayout(row)
        lid_hint = QLabel('A API Key é guardada no cofre de credenciais do sistema. Não configure o servidor na internet sem HTTPS e autenticação.')
        lid_hint.setWordWrap(True)
        lid_hint.setObjectName('sub')
        lid.addWidget(lid_hint)
        pr = self._card(layout)
        pr.addWidget(QLabel('Prowlarr  •  API de indexadores'))
        pr.addWidget(QLabel('Servidor (normalmente http://localhost:9696)'))
        self.prowlarr_url = QLineEdit(str(self.settings.value('prowlarrUrl', 'http://localhost:9696')))
        pr.addWidget(self.prowlarr_url)
        pr.addWidget(QLabel('API Key  •  Prowlarr → Settings → General'))
        self.prowlarr_key = QLineEdit()
        self.prowlarr_key.setEchoMode(QLineEdit.Password)
        self.prowlarr_key.setPlaceholderText('Cole para salvar; chave armazenada no cofre')
        pr.addWidget(self.prowlarr_key)
        prrow = QHBoxLayout()
        p_save = QPushButton('Salvar Prowlarr')
        p_save.clicked.connect(self.save_prowlarr)
        prrow.addWidget(p_save)
        p_test = QPushButton('Testar conexão')
        p_test.clicked.connect(self.test_prowlarr)
        prrow.addWidget(p_test)
        pr.addLayout(prrow)

        qb = self._card(layout)
        qb.addWidget(QLabel('qBittorrent  •  WebUI'))
        qb.addWidget(QLabel('Ative Ferramentas → Opções → Interface Web no qBittorrent'))
        self.qbit_url = QLineEdit(str(self.settings.value('qbitUrl', 'http://localhost:8080')))
        qb.addWidget(self.qbit_url)
        self.qbit_user = QLineEdit(str(self.settings.value('qbitUser', 'admin')))
        self.qbit_user.setPlaceholderText('Usuário da WebUI')
        qb.addWidget(self.qbit_user)
        self.qbit_password = QLineEdit()
        self.qbit_password.setEchoMode(QLineEdit.Password)
        self.qbit_password.setPlaceholderText('Senha da WebUI; armazenada no cofre')
        qb.addWidget(self.qbit_password)
        qbrow = QHBoxLayout()
        q_save = QPushButton('Salvar qBittorrent')
        q_save.clicked.connect(self.save_qbit)
        qbrow.addWidget(q_save)
        q_test = QPushButton('Testar conexão')
        q_test.clicked.connect(self.test_qbit)
        qbrow.addWidget(q_test)
        qb.addLayout(qbrow)
        warning = QLabel('IMPORTANTE: mantenha estas WebUIs restritas ao PC/rede confiável. Para acesso remoto, use HTTPS/VPN e autenticação. O programa não configura trackers automaticamente.')
        warning.setObjectName('sub')
        warning.setWordWrap(True)
        qb.addWidget(warning)
        jf = self._card(layout)
        jf.addWidget(QLabel('Jellyfin • Biblioteca e playlists pessoais'))
        jf.addWidget(QLabel('Servidor (normalmente http://localhost:8096)'))
        self.jellyfin_url = QLineEdit(str(self.settings.value('jellyfinUrl', 'http://localhost:8096')))
        jf.addWidget(self.jellyfin_url)
        jf.addWidget(QLabel('Conta com acesso à biblioteca de música e permissão para playlists'))
        self.jellyfin_username = QLineEdit(str(self.settings.value('jellyfinUser', '')))
        self.jellyfin_username.setPlaceholderText('Usuário Jellyfin')
        jf.addWidget(self.jellyfin_username)
        self.jellyfin_password = QLineEdit()
        self.jellyfin_password.setEchoMode(QLineEdit.Password)
        self.jellyfin_password.setPlaceholderText('Senha (não é salva; trocada por token no cofre)')
        jf.addWidget(self.jellyfin_password)
        row_jf = QHBoxLayout()
        jf_login = QPushButton('Conectar Jellyfin')
        jf_login.setObjectName('primary')
        jf_login.clicked.connect(self.login_jellyfin)
        row_jf.addWidget(jf_login)
        jf_test = QPushButton('Testar Jellyfin')
        jf_test.clicked.connect(self.test_jellyfin)
        row_jf.addWidget(jf_test)
        jf.addLayout(row_jf)
        jf.addWidget(QLabel('Jellyfin deve indexar a mesma pasta musical para permitir reutilizar músicas existentes. Não baixa áudio de outras fontes.'))
        layout.addStretch()
        scroll.setWidget(page)
        self.stack.addWidget(scroll)


    def _jellyfin_client(self) -> JellyfinClient:
        import keyring
        url = str(self.settings.value('jellyfinUrl', 'http://localhost:8096'))
        token = keyring.get_password(APP_ID, 'jellyfin-token') or ''
        user_id = str(self.settings.value('jellyfinUserId',''))
        if not token or not user_id:
            raise JellyfinError('Conecte sua conta Jellyfin em Configurações.')
        return JellyfinClient(url, token, user_id)

    def login_jellyfin(self):
        import keyring
        url = self.jellyfin_url.text().strip()
        username = self.jellyfin_username.text().strip()
        password = self.jellyfin_password.text()
        try:
            client = JellyfinClient(url)
            if not username or not password:
                raise JellyfinError('Informe seu usuário e senha Jellyfin.')
        except Exception as exc:
            QMessageBox.warning(self, 'Jellyfin', str(exc))
            return
        self.jellyfin_info.setText('Autenticando com Jellyfin...')
        def job():
            return client.authenticate(username,password)
        def ready(data):
            keyring.set_password(APP_ID, 'jellyfin-token', data['token'])
            self.settings.setValue('jellyfinUrl',url)
            self.settings.setValue('jellyfinUser',username)
            self.settings.setValue('jellyfinUserId',data['user_id'])
            self.jellyfin_password.clear()
            self.jellyfin_info.setText('Conectado como ' + data['user'] + '. Token salvo no cofre do Windows.')
        self._thread_lidarr(job,ready,'Jellyfin')

    def test_jellyfin(self):
        try:
            client = self._jellyfin_client()
        except Exception as exc:
            QMessageBox.warning(self,'Jellyfin',str(exc));return
        self._thread_lidarr(lambda:client.status(),
            lambda data: QMessageBox.information(self,'Jellyfin',
                'Conectado ao Jellyfin ' + str(data.get('Version') or '') + ' (' + str(data.get('ServerName') or '') + ')'), 'Jellyfin')

    def _make_jellyfin(self):
        page=QWidget()
        layout=QVBoxLayout(page)
        layout.setContentsMargins(0,0,0,0)
        layout.setSpacing(13)
        title=QLabel('◉ Jellyfin • Sua biblioteca de músicas')
        title.setObjectName('headline')
        layout.addWidget(title)
        desc=QLabel('Escute e organize FLACs já indexados no seu servidor Jellyfin. As playlists não duplicam nem baixam os arquivos.')
        desc.setWordWrap(True)
        desc.setObjectName('sub')
        layout.addWidget(desc)
        controls = QGridLayout()
        controls.setSpacing(8)
        for idx, (caption, callback) in enumerate([('Carregar biblioteca', self.load_jellyfin),
                                                 ('Criar playlist da análise FLAC', self.create_jellyfin_playlist),
                                                 ('Atualizar índice do servidor', self.refresh_jellyfin_library),
                                                 ('Abrir Jellyfin', self.open_jellyfin)]):
            b = QPushButton(caption)
            b.clicked.connect(callback)
            controls.addWidget(b, idx // 2, idx % 2)
        layout.addLayout(controls)
        self.jellyfin_info=QLabel('Conecte Jellyfin em Configurações e carregue a biblioteca.\nAs músicas precisam existir no Jellyfin para entrar em suas playlists.')
        self.jellyfin_info.setWordWrap(True)
        self.jellyfin_info.setObjectName('sub')
        layout.addWidget(self.jellyfin_info)
        name_row=QHBoxLayout()
        name_row.addWidget(QLabel('Nome da playlist:'))
        self.jellyfin_playlist_name=QLineEdit('Playlist FLAC')
        name_row.addWidget(self.jellyfin_playlist_name,stretch=1)
        layout.addLayout(name_row)
        self.jellyfin_table=QTableWidget(0,4)
        self._style_table(self.jellyfin_table,['Música','Artista','Álbum','Jellyfin ID'])
        self.jellyfin_table.horizontalHeader().setSectionResizeMode(0,QHeaderView.Stretch)
        self.jellyfin_table.horizontalHeader().setSectionResizeMode(1,QHeaderView.Stretch)
        self.jellyfin_table.horizontalHeader().setSectionResizeMode(2,QHeaderView.Stretch)
        layout.addWidget(self.jellyfin_table,stretch=1)
        layout.addWidget(QLabel('Nota: FLAC indicado pelo Jellyfin é uma informação de mídia do servidor, não prova de origem lossless.'))
        self.stack.addWidget(page)

    def load_jellyfin(self):
        try:
            client=self._jellyfin_client()
        except Exception as exc:
            QMessageBox.warning(self,'Jellyfin',str(exc));return
        self.jellyfin_info.setText('Consultando os arquivos FLAC indexados no Jellyfin...')
        def job():
            return client.music()
        def ready(items):
            from jellyfin_api import jellyfin_flac_candidate
            self.jellyfin_items=items
            entries=[p for item in items if (p:=jellyfin_flac_candidate(item))]
            self.jellyfin_table.setRowCount(len(entries))
            for row,item in enumerate(entries):
                for col,key in enumerate(('title','artist','album','id')):
                    self.jellyfin_table.setItem(row,col,QTableWidgetItem(item[key]))
            self.jellyfin_info.setText(f'{len(items)} músicas indexadas • {len(entries)} anunciadas como FLAC. Nenhuma música foi baixada.')
        self._thread_lidarr(job,ready,'Jellyfin')

    def refresh_jellyfin_library(self):
        try:
            client=self._jellyfin_client()
        except Exception as exc:
            QMessageBox.warning(self,'Jellyfin',str(exc));return
        if QMessageBox.question(self,'Jellyfin','Solicitar uma nova varredura da biblioteca no servidor?',
                                QMessageBox.Yes|QMessageBox.No,QMessageBox.No)!=QMessageBox.Yes:
            return
        self._thread_lidarr(lambda:client.refresh_library(),
            lambda data: self.jellyfin_info.setText('Atualização solicitada. Use Carregar biblioteca após a varredura.'),'Jellyfin')

    def open_jellyfin(self):
        try:
            client=self._jellyfin_client()
            QDesktopServices.openUrl(QUrl(client.base_url))
        except Exception as exc:
            QMessageBox.warning(self,'Jellyfin',str(exc))

    def create_jellyfin_playlist(self):
        if not self.flac_songs:
            QMessageBox.information(self,'Jellyfin','Analise uma playlist na aba Busca FLAC antes de criar.');return
        try:
            client=self._jellyfin_client()
        except Exception as exc:
            QMessageBox.warning(self,'Jellyfin',str(exc));return
        name=self.jellyfin_playlist_name.text().strip() or 'Playlist FLAC'
        import copy
        songs=copy.deepcopy(self.flac_songs)
        self.jellyfin_info.setText('Conferindo músicas disponíveis no Jellyfin...')
        def job():
            items=client.music()
            count=link_jellyfin_songs(songs,items)
            ids=[s.jellyfin_id for s in songs if s.jellyfin_id]
            if not ids:
                return songs,count,None,len(items)
            report=client.create_playlist(name,ids)
            return songs,count,report,len(items)
        def ready(data):
            songs,count,report,total=data
            self.flac_songs=songs
            self.draw_flac_tracks()
            if report:
                self.jellyfin_info.setText(f'Playlist "{name}" criada no Jellyfin com {report["count"]} faixa(s) na ordem original. {len(songs)-len([s for s in songs if s.jellyfin_id])} não foram encontradas.')
                QMessageBox.information(self,'Jellyfin',f'Playlist criada: {name} • {report["count"]} faixa(s). Músicas ausentes foram ignoradas.')
            else:
                self.jellyfin_info.setText(f'Nenhuma faixa da playlist corresponde aos {total} itens Jellyfin.')
                QMessageBox.information(self,'Jellyfin','Nenhuma música FLAC correspondente foi localizada no Jellyfin. Carregue sua biblioteca no servidor primeiro.')
        self._thread_lidarr(job,ready,'Jellyfin')

    def _make_flac_finder(self):
        """Lossless-only flow: Spotify metadata → local verified FLAC → Lidarr album search."""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 8, 10)
        layout.setSpacing(12)
        heading = QLabel('◇ Playlist de Referência → Coleção FLAC')
        heading.setObjectName('headline')
        layout.addWidget(heading)
        sub = QLabel('Cole aqui a playlist do Spotify usada como REFERÊNCIA. O spotDL extrai apenas os nomes/ISRC (sem baixar MP3/M4A); o programa encontra FLACs já existentes no seu PC e no Jellyfin e permite buscar os álbuns faltantes em FLAC via Lidarr.')
        sub.setWordWrap(True)
        sub.setObjectName('sub')
        layout.addWidget(sub)

        card = self._card(layout)
        card.addWidget(QLabel('LINK DA PLAYLIST USADA COMO REFERÊNCIA (SPOTIFY)'))
        row = QHBoxLayout()
        self.flac_url = QLineEdit()
        self.flac_url.setPlaceholderText('https://open.spotify.com/playlist/...')
        self.flac_url.returnPressed.connect(self.analyze_flac_playlist)
        row.addWidget(self.flac_url, stretch=1)
        self.flac_analyze_btn = QPushButton('1. Analisar playlist')
        self.flac_analyze_btn.setObjectName('primary')
        self.flac_analyze_btn.clicked.connect(self.analyze_flac_playlist)
        row.addWidget(self.flac_analyze_btn)
        card.addLayout(row)
        card.addWidget(QLabel('PASTA PARA VERIFICAR FLAC (LOCAL OU COMPARTILHADA COM LIDARR)'))
        location = QHBoxLayout()
        self.flac_folder = QLineEdit(str(self.settings.value('flacFolder', self.base)))
        location.addWidget(self.flac_folder, stretch=1)
        folder_btn = QPushButton('Selecionar pasta')
        folder_btn.clicked.connect(self.pick_flac_folder)
        location.addWidget(folder_btn)
        card.addLayout(location)
        self.flac_state = QLabel('Pronto para analisar. Você poderá solicitar buscas somente após conferir a lista.')
        self.flac_state.setWordWrap(True)
        self.flac_state.setObjectName('sub')
        card.addWidget(self.flac_state)

        self.flac_counter = QLabel('0 FLAC confirmado  •  0 aguardando  •  0 não catalogado')
        self.flac_counter.setObjectName('statvalue')
        layout.addWidget(self.flac_counter)
        self.flac_table = QTableWidget(0, 6)
        self._style_table(self.flac_table, ['#', 'Faixa', 'Artista', 'Álbum', 'Estado', 'Qualidade'])
        self.flac_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.flac_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.flac_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.flac_table.setMinimumHeight(290)
        self.flac_table.itemSelectionChanged.connect(self.show_flac_track)
        layout.addWidget(self.flac_table)
        self.flac_track_note = QLabel('Selecione uma faixa para ver o motivo do resultado e o caminho do arquivo.')
        self.flac_track_note.setWordWrap(True)
        self.flac_track_note.setObjectName('sub')
        layout.addWidget(self.flac_track_note)

        actions = QGridLayout()
        actions.setSpacing(8)
        self.flac_search_btn = QPushButton('2. Buscar álbuns no Lidarr')
        self.flac_search_btn.setObjectName('primary')
        self.flac_search_btn.clicked.connect(self.search_missing_flacs)
        actions.addWidget(self.flac_search_btn, 0, 0)
        self.flac_recheck_btn = QPushButton('↻ Reverificar FLAC')
        self.flac_recheck_btn.clicked.connect(self.recheck_flacs)
        actions.addWidget(self.flac_recheck_btn, 0, 1)
        self.flac_m3u_btn = QPushButton('Exportar .m3u8')
        self.flac_m3u_btn.clicked.connect(self.export_flac_playlist)
        actions.addWidget(self.flac_m3u_btn, 0, 2)
        mobile_btn = QPushButton('Exportar para celular')
        mobile_btn.clicked.connect(self.export_mobile_playlist)
        actions.addWidget(mobile_btn, 1, 0)
        jelly_btn = QPushButton('Criar no Jellyfin')
        jelly_btn.clicked.connect(self.create_jellyfin_playlist)
        actions.addWidget(jelly_btn, 1, 1)
        layout.addLayout(actions)
        info = QLabel('IMPORTANTE: cada busca é por álbum completo, não por faixa. Sem artistas/álbuns cadastrados no Lidarr, será indicado “Não catalogada”. A busca não garante FLAC nem disponibilidade. Verificar codec/16-24 bits não comprova a origem lossless: conversões artificiais ainda exigem auditoria especializada.')
        info.setWordWrap(True)
        info.setObjectName('sub')
        layout.addWidget(info)
        layout.addStretch()
        scroll.setWidget(page)
        self.stack.addWidget(scroll)

    def pick_flac_folder(self):
        chosen = QFileDialog.getExistingDirectory(self, 'Pasta FLAC', self.flac_folder.text())
        if chosen:
            self.flac_folder.setText(chosen)
            self.settings.setValue('flacFolder', chosen)

    def _flac_task(self, fn, handle):
        if self.flac_busy:
            return
        self.flac_busy = True
        self.flac_analyze_btn.setEnabled(False)
        self.flac_search_btn.setEnabled(False)
        self.flac_recheck_btn.setEnabled(False)
        job = LidarrWorker(fn, self)
        self.lidarr_threads.add(job)
        def finished(data, error):
            self.flac_busy = False
            self.flac_analyze_btn.setEnabled(True)
            self.flac_search_btn.setEnabled(True)
            self.flac_recheck_btn.setEnabled(True)
            if error:
                self.flac_state.setText('Falha: ' + str(error))
                QMessageBox.warning(self, 'Busca FLAC', str(error))
            else:
                handle(data)
        def cleanup():
            self.lidarr_threads.discard(job)
            job.deleteLater()
        job.done.connect(finished)
        job.finished.connect(cleanup)
        job.start()

    def analyze_flac_playlist(self):
        from uuid import uuid4
        url = self.flac_url.text().strip()
        service, message = identify_media_url(url)
        if service != 'Spotify' or not is_playlist_link(url):
            QMessageBox.information(self, APP, 'O localizador lê metadados de playlists Spotify. Para TIDAL, use Downloads e tiddl em HIGH/MAX.')
            return
        spotdl_bin = executable('spotdl')
        if not spotdl_bin:
            QMessageBox.warning(self, APP, 'spotDL ausente. Execute instalar.bat.')
            return
        folder = Path(self.flac_folder.text()).expanduser()
        self.settings.setValue('flacFolder', str(folder))
        self.flac_state.setText('Consultando metadados sem baixar áudio e verificando biblioteca local...')
        metadata_path = app_data() / 'playlists' / (uuid4().hex + '.spotdl')
        try:
            jelly_client = self._jellyfin_client()
        except Exception:
            jelly_client = None
        try:
            client = self._lidarr_client()
        except Exception as exc:
            client = None
            client_err = str(exc)
        else:
            client_err = ''
        def job():
            songs = export_spotify_playlist(url, spotdl_bin, metadata_path)
            try:
                library, truncated = scan_flacs(folder)
                apply_local_matches(songs, library)
                lidarr_error = client_err
                if client:
                    try:
                        albums = client.albums()
                        artists = client.artists()
                        lidarr_album_matches(songs, albums, artists)
                        remote_info = find_remote_album_candidates(client, songs, artists)
                        if remote_info['errors']:
                            lidarr_error = ('Algumas consultas do catálogo falharam: ' + remote_info['errors'][0])
                    except Exception as exc:
                        lidarr_error = str(exc)
                jelly_count = 0
                if jelly_client:
                    try:
                        jelly_count = link_jellyfin_songs(songs, jelly_client.music())
                    except Exception as exc:
                        lidarr_error += ' Jellyfin: ' + str(exc)
                return (songs, len(library), truncated, lidarr_error, jelly_count)
            finally:
                metadata_path.unlink(missing_ok=True)
        def handle(data):
            self.flac_songs, n_files, truncated, lidarr_error, jelly_count = data
            self.flac_metadata_url = url
            self.draw_flac_tracks()
            note = f'{len(self.flac_songs)} faixas de playlist • {n_files} FLACs locais examinados • {jelly_count} músicas no Jellyfin.'
            if truncated:
                note += ' Varredura limitada a 20 mil FLACs.'
            if lidarr_error:
                note += ' Lidarr: ' + lidarr_error
            self.flac_state.setText(note)
        self._flac_task(job, handle)

    def draw_flac_tracks(self):
        self.flac_table.setRowCount(len(self.flac_songs))
        counts = {'FLAC confirmado': 0, 'FLAC no Jellyfin': 0, 'Álbum no Lidarr': 0, 'Busca solicitada': 0, 'Não catalogada': 0}
        for i, s in enumerate(self.flac_songs):
            counts[s.status] = counts.get(s.status, 0) + 1
            for col, value in enumerate((i+1, s.title, s.artist, s.album, s.status, s.display_quality())):
                self.flac_table.setItem(i, col, QTableWidgetItem(str(value)))
        self.flac_counter.setText(f'{counts["FLAC confirmado"]} FLAC local • {counts["FLAC no Jellyfin"]} FLAC Jellyfin • {counts["Álbum no Lidarr"] + counts["Busca solicitada"] + counts.get("Catálogo encontrado", 0)} pendentes no Lidarr  •  {counts["Não catalogada"]} não catalogadas')

    def show_flac_track(self):
        row = self.flac_table.currentRow()
        if 0 <= row < len(self.flac_songs):
            s = self.flac_songs[row]
            self.flac_track_note.setText(f'{s.artist} — {s.title} | {s.note or s.status}' + (f'\nArquivo: {s.path}' if s.path else ''))

    def search_missing_flacs(self):
        if not self.flac_songs:
            QMessageBox.information(self, APP, 'Primeiro analise uma playlist.')
            return
        ids = sorted({s.album_id for s in self.flac_songs if s.album_id > 0 and s.status not in ('FLAC confirmado','FLAC no Jellyfin')})
        additions = {(s.artist_id, s.catalogue_record.get('foreignAlbumId')) for s in self.flac_songs if s.status == 'Catálogo encontrado' and s.catalogue_record and s.artist_id}
        if not ids and not additions:
            QMessageBox.information(self, APP, 'Nenhum álbum faltante está cadastrado no Lidarr. Cadastre os artistas/álbuns na interface Lidarr e analise novamente.')
            return
        reply = QMessageBox.question(self, 'Solicitar buscas de álbuns',
            f'Solicitar busca de {len(ids)} álbum(ns) e cadastrar {len(additions)} lançamento(s) ausente(s) no Lidarr?\n\n'
            'Isso poderá adicionar álbuns à sua biblioteca. Os perfis de qualidade e indexadores do Lidarr definem o que será obtido. '
            'Não há garantia de arquivo FLAC nem de direitos sobre o conteúdo.',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply != QMessageBox.Yes:
            return
        try:
            client = self._lidarr_client()
        except Exception as exc:
            QMessageBox.warning(self, 'Lidarr', str(exc))
            return
        import copy
        songs = copy.deepcopy(self.flac_songs)
        self.flac_state.setText('Solicitando busca dos álbuns cadastrados...')
        def job():
            return songs, request_missing_albums(client, songs)
        def handle(data):
            self.flac_songs, report = data
            self.draw_flac_tracks()
            self.flac_state.setText(f'{len(report["registered"])} álbuns cadastrados, {len(report["submitted"])} busca(s) enviada(s) ao Lidarr. {len(report["errors"])} erro(s). Reverifique após a importação.')
            if report['errors']:
                QMessageBox.warning(self, 'Lidarr', str(report['errors'][:5]))
        self._flac_task(job, handle)

    def recheck_flacs(self):
        if not self.flac_songs:
            QMessageBox.information(self, APP, 'Primeiro analise uma playlist.')
            return
        import copy
        songs = copy.deepcopy(self.flac_songs)
        root = Path(self.flac_folder.text()).expanduser()
        self.flac_state.setText('Conferindo os FLACs disponíveis no disco...')
        def job():
            files, truncated = scan_flacs(root)
            apply_local_matches(songs, files)
            return songs, len(files), truncated
        def handle(data):
            self.flac_songs, total, truncated = data
            self.draw_flac_tracks()
            self.flac_state.setText(f'Reverificação concluída: {total} arquivo(s) FLAC lidos.' + (' Varredura limitada.' if truncated else ''))
        self._flac_task(job, handle)

    def export_flac_playlist(self):
        if not self.flac_songs:
            QMessageBox.information(self, APP, 'Analise a playlist primeiro.')
            return
        filename, _ = QFileDialog.getSaveFileName(self, 'Salvar playlist FLAC',
                                      str(self.base / 'Minha Playlist FLAC.m3u8'), 'Playlist M3U8 (*.m3u8)')
        if filename:
            try:
                quantity = generate_m3u(self.flac_songs, Path(filename))
                QMessageBox.information(self, APP, f'{quantity} faixa(s) FLAC incluídas na playlist. As faltantes não foram inventadas nem convertidas.')
            except Exception as exc:
                QMessageBox.warning(self, APP, str(exc))

    def export_mobile_playlist(self):
        if not self.flac_songs:
            QMessageBox.information(self,APP,'Analise a playlist FLAC primeiro.');return
        folder=QFileDialog.getExistingDirectory(self,'Pasta para exportar ao celular',str(self.base))
        if not folder:
            return
        import copy
        songs=copy.deepcopy(self.flac_songs)
        name=self.jellyfin_playlist_name.text().strip() or 'Playlist FLAC'
        self.flac_state.setText('Copiando apenas FLACs existentes; preservando tags, capas e ordem da playlist...')
        def job():
            return export_mobile_package(songs,Path(folder),name)
        def ready(info):
            self.flac_state.setText(f'Pacote para celular pronto: {info["tracks"]} posições de playlist • {info["unique_files"]} FLACs únicos • {info["excluded"]} não disponíveis.')
            QMessageBox.information(self,'Playlist para celular',
                f'Playlist: {info["playlist"]}\nArquivos FLAC únicos: {info["unique_files"]}\n'
                'Copie a pasta inteira para o celular. A playlist usa caminhos relativos.')
        self._flac_task(job,ready)


    # --------------------- Sincronização inteligente ---------------------
    def _make_sync(self):
        page=QWidget()
        layout=QVBoxLayout(page)
        layout.setContentsMargins(0,0,0,0)
        layout.setSpacing(12)
        title=QLabel('↻ Sincronização de Playlists de Referência (FLAC)')
        title.setObjectName('headline')
        layout.addWidget(title)
        desc=QLabel('Cadastre suas playlists Spotify usadas como referência. O programa verifica FLACs já existentes → Jellyfin → álbuns ausentes no Lidarr. '
                    'Nunca baixa MP3 e não converte arquivos com perdas para FLAC.')
        desc.setWordWrap(True)
        desc.setObjectName('sub')
        layout.addWidget(desc)
        card=self._card(layout)
        card.addWidget(QLabel('CADASTRAR PLAYLIST DE REFERÊNCIA (SPOTIFY) • UMA VEZ'))
        row=QHBoxLayout()
        self.sync_url=QLineEdit()
        self.sync_url.setPlaceholderText('https://open.spotify.com/playlist/...')
        self.sync_url.returnPressed.connect(self.sync_add)
        row.addWidget(self.sync_url,stretch=1)
        self.sync_add_button=QPushButton('Adicionar')
        self.sync_add_button.setObjectName('primary')
        self.sync_add_button.clicked.connect(self.sync_add)
        row.addWidget(self.sync_add_button)
        card.addLayout(row)
        row2=QHBoxLayout()
        row2.addWidget(QLabel('Modo:'))
        self.sync_mode=QComboBox()
        for mode,label in MODES.items(): self.sync_mode.addItem(label,mode)
        row2.addWidget(self.sync_mode)
        row2.addWidget(QLabel('Atualizar:'))
        self.sync_interval=QComboBox()
        for txt,mins in [('Manual',0),('30 min',30),('1 hora',60),('3 horas',180),('12 horas',720)]:
            self.sync_interval.addItem(txt,mins)
        self.sync_interval.currentIndexChanged.connect(self.set_sync_interval)
        row2.addWidget(self.sync_interval)
        row2.addStretch()
        card.addLayout(row2)
        self.sync_table=QTableWidget(0,7)
        self._style_table(self.sync_table,['Nome','Modo','Faixas','FLAC local','Pendentes','Última atualização','Situação'])
        self.sync_table.horizontalHeader().setSectionResizeMode(0,QHeaderView.Stretch)
        self.sync_table.horizontalHeader().setSectionResizeMode(6,QHeaderView.Stretch)
        self.sync_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.sync_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.sync_table.itemSelectionChanged.connect(self.sync_select)
        self.sync_table.setMinimumHeight(200)
        layout.addWidget(self.sync_table)
        sync_actions = QGridLayout()
        sync_actions.setSpacing(8)
        btn_defs = [
            ('↻ Sincronizar selecionada', self.sync_run),
            ('Sincronizar todas', self.sync_run_all),
            ('Solicitar álbuns no Lidarr', self.sync_request_lidarr),
            ('Publicar Jellyfin', self.sync_publish_jellyfin),
            ('Exportar ausentes (.csv)', self.sync_export_missing),
            ('Exportar para celular', self.sync_export_mobile),
            ('Abrir playlist .m3u8', self.sync_open_file),
            ('Salvar modo', self.sync_save_mode),
            ('Remover do cadastro', self.sync_remove),
        ]
        for idx, (text, handler) in enumerate(btn_defs):
            btn = QPushButton(text)
            btn.clicked.connect(handler)
            sync_actions.addWidget(btn, idx // 3, idx % 3)
        layout.addLayout(sync_actions)
        self.sync_state=QLabel('Cadastre uma playlist para iniciar. Músicas existentes são reutilizadas; nenhuma faixa é apagada.')
        self.sync_state.setObjectName('sub')
        self.sync_state.setWordWrap(True)
        layout.addWidget(self.sync_state)
        self.sync_tracks=QTableWidget(0,5)
        self._style_table(self.sync_tracks,['#','Título','Artista','Resultado','Qualidade'])
        self.sync_tracks.horizontalHeader().setSectionResizeMode(1,QHeaderView.Stretch)
        self.sync_tracks.horizontalHeader().setSectionResizeMode(2,QHeaderView.Stretch)
        layout.addWidget(self.sync_tracks,stretch=1)
        history=QPushButton('Mostrar histórico de sincronizações')
        history.clicked.connect(self.sync_show_history)
        layout.addWidget(history)
        self.stack.addWidget(page)

    def sync_from_dashboard(self):
        url = self.ref_playlist_quick.text().strip() or self.quick_playlist.text().strip()
        self.sync_url.setText(url)
        self._switch(TAB_SYNC)
        if self.sync_url.text(): self.sync_add()

    def sync_add(self):
        url=self.sync_url.text().strip()
        try:
            ident=self.sync_store.add(url,mode=self.sync_mode.currentData())
            self.refresh_sync_list(select_id=ident)
            self.sync_state.setText('Playlist cadastrada. Clique em Sincronizar selecionada para localizar FLACs.')
        except Exception as exc:
            QMessageBox.warning(self,APP,str(exc))

    def sync_selected(self):
        row=self.sync_table.currentRow()
        if row<0: return None
        item=self.sync_table.item(row,0)
        return item.data(Qt.UserRole) if item else None

    def refresh_sync_list(self, select_id=None):
        items=self.sync_store.list()
        if select_id is None: select_id=self.sync_selected()
        self.sync_table.blockSignals(True)
        self.sync_table.setRowCount(len(items))
        chosen=-1
        for row,p in enumerate(items):
            if p['id']==select_id: chosen=row
            for col,value in enumerate((p['name'],MODES.get(p['mode'],p['mode']),p['last_count'],
                                         p['last_found'],p['last_pending'],p['last_sync'][:19].replace('T',' '),
                                         ('Falha: '+p['last_error'][:64] if p['last_error'] else 'Pronta'))):
                it=QTableWidgetItem(str(value))
                if col==0: it.setData(Qt.UserRole,p['id'])
                self.sync_table.setItem(row,col,it)
        if chosen<0 and items: chosen=0
        if chosen>=0: self.sync_table.selectRow(chosen)
        self.sync_table.blockSignals(False)
        self.sync_select()

    def sync_select(self):
        ident=self.sync_selected()
        if not ident:
            self.sync_tracks.setRowCount(0)
            return
        p=self.sync_store.get(ident)
        self.sync_mode.blockSignals(True)
        self.sync_mode.setCurrentIndex(max(0,self.sync_mode.findData(p['mode'])))
        self.sync_mode.blockSignals(False)
        songs=self.sync_store.tracks(ident)
        self.sync_tracks.setRowCount(len(songs))
        for row,s in enumerate(songs):
            for col,value in enumerate((row+1,s.title,s.artist,s.status,s.display_quality())):
                self.sync_tracks.setItem(row,col,QTableWidgetItem(str(value)))

    def sync_save_mode(self):
        ident=self.sync_selected()
        if not ident:
            QMessageBox.information(self,APP,'Selecione uma playlist.');return
        new_mode=self.sync_mode.currentData()
        old_mode=self.sync_store.get(ident)['mode']
        if new_mode=='rebuild' and old_mode!=new_mode:
            if QMessageBox.question(self,APP,'Reconstruir removerá referências antigas da playlist local, mas nunca arquivos de áudio. Continuar?',
                                    QMessageBox.Yes|QMessageBox.No,QMessageBox.No)!=QMessageBox.Yes: return
        self.sync_store.set_mode(ident,new_mode)
        self.refresh_sync_list(select_id=ident)
        self.sync_state.setText('Modo salvo: '+MODES[new_mode])

    def sync_run(self):
        ident=self.sync_selected()
        if not ident:
            QMessageBox.information(self,APP,'Cadastre ou selecione uma playlist.');return
        self.sync_start(ident)

    def sync_run_all(self):
        ids=[p['id'] for p in self.sync_store.list() if p['enabled']]
        if not ids:
            QMessageBox.information(self,APP,'Nenhuma playlist cadastrada.');return
        if self.sync_busy:
            QMessageBox.information(self,APP,'Uma sincronização já está em andamento.');return
        self.sync_auto_queue=list(ids)
        self.sync_next()

    def sync_auto_tick(self):
        if self.sync_busy or self.shutting_down: return
        self.sync_auto_queue=[p['id'] for p in self.sync_store.list() if p['enabled']]
        self.sync_next()

    def sync_next(self):
        if not self.sync_busy and self.sync_auto_queue:
            self.sync_start(self.sync_auto_queue.pop(0))

    def set_sync_interval(self,*_):
        if not hasattr(self,'sync_timer'): return
        minutes=int(self.sync_interval.currentData() or 0)
        self.settings.setValue('syncMinutes',minutes)
        self.sync_timer.stop()
        if minutes: self.sync_timer.start(minutes*60*1000)

    def sync_start(self,ident):
        if self.sync_busy or self.shutting_down: return
        program=executable('spotdl')
        if not program:
            self.sync_state.setText('Instale o spotDL em instalar.bat antes de sincronizar.')
            return
        try:
            lidarr=self._lidarr_client()
        except Exception:
            lidarr=None
        try:
            jellyfin=self._jellyfin_client()
        except Exception:
            jellyfin=None
        root=Path(self.flac_folder.text()).expanduser()
        dest=self.base/'Playlists FLAC'
        from flac_matcher import export_spotify_playlist
        from uuid import uuid4
        self.sync_busy=True
        self.sync_state.setText('Lendo metadados, validando FLACs locais e montando playlist...')
        tmp=app_data()/'playlists'/(uuid4().hex+'.spotdl')
        def fetch(url):
            try: return export_spotify_playlist(url,program,tmp)
            finally: tmp.unlink(missing_ok=True)
        job=LidarrWorker(lambda:sync_playlist(self.sync_store,ident,fetch,root,dest,lidarr,jellyfin),self)
        self.lidarr_threads.add(job)
        def done(result,error):
            self.sync_busy=False
            if error:
                self.sync_state.setText('Falha na sincronização: '+str(error))
            else:
                self.sync_state.setText(f'{result["name"]}: {result["found"]}/{result["total"]} FLACs locais. '
                    f'{result["pending"]} pendentes • {result["cached"]} reutilizados do cache. '
                    + (' • '.join(result['warnings'][:2]) if result['warnings'] else ''))
                self.refresh_sync_list(select_id=ident)
                if self.sync_store.get(ident)['jellyfin_id']:
                    self.sync_update_jellyfin_background(ident)
            QTimer.singleShot(500,self.sync_next)
        def cleanup():
            self.lidarr_threads.discard(job)
            job.deleteLater()
        job.done.connect(done)
        job.finished.connect(cleanup)
        job.start()

    def sync_request_lidarr(self):
        ident=self.sync_selected()
        if not ident:
            QMessageBox.information(self,APP,'Selecione uma playlist.');return
        songs=self.sync_store.tracks(ident)
        count=len({(f'album:{s.album_id}' if s.album_id else f'catalogue:{s.artist_id}:{s.catalogue_record.get("foreignAlbumId")}') for s in songs if not s.path and s.status != 'FLAC no Jellyfin' and (s.album_id or (s.status=='Catálogo encontrado' and s.artist_id and s.catalogue_record.get('foreignAlbumId')))})
        if count==0:
            QMessageBox.information(self,APP,'Nenhum álbum pendente identificado no Lidarr. Sincronize ou cadastre o artista primeiro.');return
        if QMessageBox.question(self,'Lidarr',f'Solicitar busca de até {count} álbum(ns) no Lidarr? '
             'As fontes/indexadores configurados determinarão disponibilidade e legalidade. FLAC não é garantido.',
             QMessageBox.Yes|QMessageBox.No,QMessageBox.No)!=QMessageBox.Yes: return
        try: client=self._lidarr_client()
        except Exception as exc:
            QMessageBox.warning(self,APP,str(exc));return
        self._thread_lidarr(lambda:request_new_albums(self.sync_store,ident,client,None),
            lambda r:(self.refresh_sync_list(select_id=ident),
                self.sync_state.setText(f'{len(r.get("submitted",[]))} álbuns solicitados. '+str(r.get('skipped','')))), 'Sincronização')

    def sync_export_missing(self):
        ident=self.sync_selected()
        if not ident: return
        path,_=QFileDialog.getSaveFileName(self,'Exportar músicas ausentes',str(self.base/'ausentes.csv'),'CSV (*.csv)')
        if path:
            f=export_missing_csv(self.sync_store.tracks(ident),path)
            self.sync_state.setText('Relatório salvo em: '+str(f))

    def sync_export_mobile(self):
        ident=self.sync_selected()
        if not ident:
            QMessageBox.information(self,APP,'Selecione uma playlist.');return
        p=self.sync_store.get(ident)
        songs=self.sync_store.tracks(ident)
        if not any(s.path and s.status=='FLAC confirmado' for s in songs):
            QMessageBox.information(self,APP,'Não há FLACs locais confirmados para exportar.');return
        path=QFileDialog.getExistingDirectory(self,'Pasta de destino no celular/PC',str(self.base))
        if not path: return
        from flac_matcher import export_mobile_package
        self.sync_state.setText('Preparando pacote portátil com FLACs locais, capas e .m3u8...')
        def ready(r):
            self.sync_state.setText(f'Pacote pronto: {r["tracks"]} posições, {r["unique_files"]} arquivos únicos. '+r['playlist'])
        self._thread_lidarr(lambda:export_mobile_package(songs,Path(path),p['name']),ready,'Exportação para celular')

    def sync_open_file(self):
        ident=self.sync_selected()
        if not ident: return
        f=Path(self.sync_store.get(ident)['output_path'])
        if f.is_file():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(f)))
        else:
            QMessageBox.information(self,APP,'Execute Sincronizar primeiro para criar a playlist .m3u8.')

    def sync_remove(self):
        ident=self.sync_selected()
        if not ident:return
        if self.sync_busy:
            QMessageBox.information(self,APP,'Aguarde terminar a sincronização.');return
        if QMessageBox.question(self,APP,'Remover a playlist do cadastro e o histórico? Arquivos FLAC não serão excluídos.',
                                 QMessageBox.Yes|QMessageBox.No,QMessageBox.No)!=QMessageBox.Yes: return
        self.sync_store.remove(ident)
        self.refresh_sync_list()

    def sync_show_history(self):
        ident=self.sync_selected()
        if not ident:return
        entries=self.sync_store.history(ident)
        msg='\n'.join(f'{h["at"]}: {h["event"]} — {h["detail"]}' for h in entries) or 'Nenhuma execução.'
        QMessageBox.information(self,'Histórico de sincronização',msg[:3800])

    def sync_publish_jellyfin(self):
        ident=self.sync_selected()
        if not ident:
            QMessageBox.information(self,APP,'Selecione uma playlist.');return
        try: client=self._jellyfin_client()
        except Exception as exc:
            QMessageBox.warning(self,'Jellyfin',str(exc));return
        songs=self.sync_store.tracks(ident)
        if not songs:
            QMessageBox.information(self,'Jellyfin','Sincronize a playlist antes de publicá-la.');return
        if QMessageBox.question(self,'Jellyfin','Criar/atualizar playlist no Jellyfin usando as faixas encontradas? '
          'No modo Espelhar/Reconstruir, referências antigas sairão da playlist Jellyfin, mas os arquivos não serão apagados.',
          QMessageBox.Yes|QMessageBox.No,QMessageBox.No)!=QMessageBox.Yes: return
        self.sync_state.setText('Conferindo Jellyfin e sincronizando itens...')
        def task():
            return self._sync_jellyfin_now(client,ident)
        def ready(r):
            self.sync_state.setText(f'Jellyfin atualizado: {r["count"]} referências de música. '+r['mode'])
        self._thread_lidarr(task,ready,'Jellyfin')

    def _sync_jellyfin_now(self,client,ident):
        from jellyfin_api import link_jellyfin_songs
        item=self.sync_store.get(ident)
        songs=self.sync_store.tracks(ident)
        link_jellyfin_songs(songs,client.music())
        ids=[s.jellyfin_id for s in songs if s.jellyfin_id]
        if not ids: raise JellyfinError('Nenhuma música correspondente encontrada no Jellyfin.')
        if item['jellyfin_id']:
            result=client.sync_playlist_items(item['jellyfin_id'],ids,item['mode'])
        else:
            result=client.create_playlist(item['name'],ids)
            self.sync_store.set_jellyfin_id(ident,result['id'])
        self.sync_store.event(ident,'Jellyfin',f'{len(ids)} referências, modo {item["mode"]}')
        return {'count':len(ids),'mode':item['mode'],'id':result['id']}

    def sync_update_jellyfin_background(self,ident):
        try: client=self._jellyfin_client()
        except Exception: return
        def ready(info):
            self.sync_state.setText(self.sync_state.text()+f' • Jellyfin: {info["count"]} faixas.')
        # avoid blocking GUI; errors stay visible in status via existing helper
        self._thread_lidarr(lambda:self._sync_jellyfin_now(client,ident),ready,'Jellyfin')

    def _switch(self, page: int, record: bool = True):
        self.stack.setCurrentIndex(page)
        for i, b in enumerate(self.nav):
            b.setChecked(i == page)
        if record:
            if self.nav_pos < len(self.nav_history) - 1:
                self.nav_history = self.nav_history[:self.nav_pos + 1]
            if not self.nav_history or self.nav_history[-1] != page:
                self.nav_history.append(page)
                self.nav_pos = len(self.nav_history) - 1
        if hasattr(self, 'back_btn'):
            self.back_btn.setEnabled(self.nav_pos > 0)
            self.fwd_btn.setEnabled(self.nav_pos < len(self.nav_history) - 1)

    def _nav_back(self):
        if self.nav_pos > 0:
            self.nav_pos -= 1
            self._switch(self.nav_history[self.nav_pos], record=False)

    def _nav_forward(self):
        if self.nav_pos < len(self.nav_history) - 1:
            self.nav_pos += 1
            self._switch(self.nav_history[self.nav_pos], record=False)

    def _omni_download(self):
        raw = self.omni_input.text().strip()
        if not raw:
            self._switch(TAB_DOWNLOADS)
            return
        svc, reason = identify_url(raw)
        if svc:
            self.links.setPlainText(raw)
            self._switch(TAB_DOWNLOADS)
            self.add_jobs()
            if not self.links.toPlainText().strip():
                self.omni_input.clear()
        else:
            QMessageBox.warning(self, 'Link inválido', reason)

    def _omni_ref(self):
        raw = self.omni_input.text().strip()
        if not raw:
            self._switch(TAB_FLAC_REF)
            return
        self.ref_playlist_quick.setText(raw)
        self.find_flac_from_quick()

    def _filter_sidebar(self, group_key: str):
        for k, btn in getattr(self, 'side_chip_btns', {}).items():
            btn.setChecked(k == group_key)
        for idx, btn in enumerate(self.nav):
            grp = self.nav_groups.get(idx, 'all')
            btn.setVisible(group_key == 'all' or grp in ('all', group_key))

    def _filter_home_cards(self, group_key: str):
        for k, btn in getattr(self, 'home_chips', {}).items():
            btn.setChecked(k == group_key)
        for tile, grp in getattr(self, 'home_tile_buttons', []):
            tile.setVisible(group_key == 'all' or grp == group_key)

    def _refresh_deps(self):
        names = ('tiddl', 'spotdl', 'ffmpeg')
        missing = [n for n in names if not executable(n)]
        extras = []
        if executable('yt-dlp'):
            extras.append('yt-dlp')
        if executable('rip'):
            extras.append('streamrip')
        if not missing:
            extra_txt = f' (+ {", ".join(extras)})' if extras else ''
            self.dep.setText(f'Pronto{extra_txt}')
        else:
            self.dep.setText('Faltando: ' + ', '.join(missing))
        info = read_tidal_token_info()
        tidal_ok = bool(info.get('connected'))
        uid_cc = f"{info['user_id'] or '?'} • {info['country_code'] or '?'}" if tidal_ok else ''
        if hasattr(self, 'home_tidal_badge'):
            self.home_tidal_badge.setText('TIDAL FLAC: Conectado ✓' if tidal_ok else 'TIDAL FLAC: Token pendente')
        if hasattr(self, 'dl_tidal_label'):
            self.dl_tidal_label.setText('TIDAL: Conectado ✓' if tidal_ok else 'TIDAL: Conecte ou cole Token')
        if hasattr(self, 'top_tidal_btn'):
            self.top_tidal_btn.setText(f'🔑 TIDAL ({info["country_code"] or "OK"})' if tidal_ok else '🔑 Token TIDAL')
        if hasattr(self, 'right_tidal_status'):
            self.right_tidal_status.setText(
                f'Conectado ({uid_cc})\nFLAC Lossless pronto.' if tidal_ok
                else 'Sem token ativo.\nConecte pelo navegador ou cole seu Token TIDAL.'
            )
        return missing

    def _sync_folder_labels(self):
        if hasattr(self, 'home_folder_badge'):
            self.home_folder_badge.setText(f'Pasta automática: {self.base}  •  Velocidade: {self._current_threads()} conexões')
        if hasattr(self, 'dl_folder_label'):
            self.dl_folder_label.setText(f'Destino: {self.base}')
        if hasattr(self, 'bottom_sub') and self.active is None:
            self.bottom_sub.setText(f'Destino: {self.base}')
        if hasattr(self, 'bottom_speed_pill'):
            self.bottom_speed_pill.setText(f'{self._current_threads()} conexões')

    def choose_base(self) -> Path:
        raw = self.path_box.text().strip()
        if not raw:
            raise ValueError('Escolha uma pasta de destino.')
        root = Path(raw).expanduser()
        root.mkdir(parents=True, exist_ok=True)
        return root

    def select_folder(self):
        chosen = QFileDialog.getExistingDirectory(self, 'Escolher pasta', self.path_box.text())
        if chosen:
            self.path_box.setText(chosen)

    def pick_download_folder(self):
        chosen = QFileDialog.getExistingDirectory(self, 'Escolher pasta de destino', str(self.base))
        if chosen:
            self.path_box.setText(chosen)
            self.base = Path(chosen)
            self.base.mkdir(parents=True, exist_ok=True)
            self.settings.setValue('output', str(self.base))
            self._sync_folder_labels()

    def save_settings(self):
        try:
            root = self.choose_base()
            self.base = root
            self.settings.setValue('output', str(root))
            self.settings.setValue('covers', 'true' if self.covers.isChecked() else 'false')
            self.settings.setValue('qualityIndex', self.quality.currentIndex())
            self.settings.setValue('spotifyQuality', self.spotify_quality.currentData())
            self.settings.setValue('downloadThreads', self.download_threads.currentData())
            if hasattr(self, 'flat_download_chk'):
                self.settings.setValue('flatDownloadFolder', 'true' if self.flat_download_chk.isChecked() else 'false')
            self._sync_folder_labels()
            QMessageBox.information(self, APP, 'Configurações salvas.')
        except Exception as exc:
            QMessageBox.warning(self, APP, str(exc))

    def _is_flat_download(self) -> bool:
        if hasattr(self, 'flat_download_chk'):
            return self.flat_download_chk.isChecked()
        return self.settings.value('flatDownloadFolder', 'true') == 'true'

    def make_process_env(self, svc: str = '') -> QProcessEnvironment:
        env = QProcessEnvironment.systemEnvironment()
        env.insert('PYTHONIOENCODING', 'utf-8')
        env.insert('PYTHONUTF8', '1')
        extra_dirs = [str(Path(sys.executable).resolve().parent)]
        ffmpeg_bin = executable('ffmpeg')
        if ffmpeg_bin:
            extra_dirs.append(str(Path(ffmpeg_bin).resolve().parent))
        current_path = env.value('PATH', '')
        prefix = os.pathsep.join(d for d in dict.fromkeys(extra_dirs) if d)
        if prefix:
            env.insert('PATH', prefix + (os.pathsep + current_path if current_path else ''))
        if svc == 'TIDAL':
            env.insert('TIDDL_PATH', str(app_data() / 'tiddl'))
            custom_auth = get_tiddl_auth_client()
            if custom_auth:
                env.insert('TIDDL_AUTH', custom_auth)
        return env

    def make_tiddl_env(self) -> QProcessEnvironment:
        return self.make_process_env('TIDAL')

    def _current_threads(self) -> int:
        val = self.download_threads.currentData() if hasattr(self, 'download_threads') else DEFAULT_THREADS
        return int(val or DEFAULT_THREADS)

    def prepare_tiddl(self, root: Path, tiddl_bin: str | None = None,
                      music_dir: Path | None = None, flat_mode: bool = False) -> int:
        major = detect_tiddl_major(tiddl_bin)
        dest = music_dir or (root / 'TIDAL')
        write_tiddl_config(
            app_data() / 'tiddl',
            dest,
            str(self.quality.currentData()),
            self.covers.isChecked(),
            major=major,
            threads=self._current_threads(),
            flat_mode=flat_mode,
        )
        return major

    def open_tidal_console_login(self):
        path = executable('tiddl')
        if not path:
            QMessageBox.warning(self, APP, 'tiddl não instalado. Execute o arquivo instalar.bat primeiro.')
            return
        try:
            root = self.choose_base()
            self.prepare_tiddl(root, path)
            env = os.environ.copy()
            env['TIDDL_PATH'] = str(app_data() / 'tiddl')
            env['PYTHONIOENCODING'] = 'utf-8'
            env['PYTHONUTF8'] = '1'
            custom_auth = get_tiddl_auth_client()
            if custom_auth:
                env['TIDDL_AUTH'] = custom_auth
            if os.name == 'nt':
                subprocess.Popen([path, 'auth', 'login'], env=env, creationflags=subprocess.CREATE_NEW_CONSOLE)
                QMessageBox.information(
                    self, APP,
                    'Uma janela de terminal foi aberta para conectar sua conta TIDAL.\n\n'
                    'Acesse o link exibido, autorize no navegador e volte ao aplicativo.'
                )
            else:
                QMessageBox.information(self, APP, f'Execute no terminal:\nTIDDL_PATH={env["TIDDL_PATH"]} tiddl auth login')
        except Exception as exc:
            QMessageBox.warning(self, APP, f'Falha ao abrir o login: {exc}')

    def tidal_login(self):
        dlg = TidalTokenDialog(self)
        dlg.tokenUpdated.connect(self._refresh_deps)
        dlg.exec()
        self._refresh_deps()

    def add_jobs(self):
        try:
            root = self.choose_base()
            self.base = root
            self.settings.setValue('output', str(root))
            self.settings.setValue('covers', 'true' if self.covers.isChecked() else 'false')
            self.settings.setValue('qualityIndex', self.quality.currentIndex())
            self.settings.setValue('spotifyQuality', self.spotify_quality.currentData())
            self.settings.setValue('downloadThreads', self._current_threads())
            flat_mode = self._is_flat_download()
            self.settings.setValue('flatDownloadFolder', 'true' if flat_mode else 'false')
            self._sync_folder_labels()
            raw_links = [s.strip() for s in self.links.toPlainText().splitlines() if s.strip()]
            if not raw_links:
                QMessageBox.information(self, APP, 'Cole ao menos um link.')
                return
            invalid = []
            valid_items = []
            for raw in dict.fromkeys(raw_links):
                svc, data = can_submit_url(raw, lossless_only=(self.download_policy.currentData() == 'flac'))
                if not svc:
                    invalid.append(raw + ': ' + data)
                    continue
                valid_items.append((svc, data))

            batch_dir = make_download_batch_dir(root) if (valid_items and flat_mode) else None
            if batch_dir is not None:
                self.last_download_dir = batch_dir
                if hasattr(self, 'open_last_btn'):
                    self.open_last_btn.setEnabled(True)
                    self.open_last_btn.setToolTip(str(batch_dir))

            count = 0
            for svc, data in valid_items:
                target_dir = batch_dir if batch_dir is not None else (root / svc)
                row = self.table.rowCount()
                self.table.insertRow(row)
                for col, value in enumerate([svc, data, 'Na fila']):
                    self.table.setItem(row, col, QTableWidgetItem(value))
                self.queue.append((svc, data, row, target_dir, flat_mode))
                count += 1
                self._update_playlist_status()
            if invalid:
                QMessageBox.warning(self, APP, 'Links ignorados:\n' + '\n'.join(invalid[:8]))
            if count:
                self.links.clear()
                self._start_next()
        except Exception as exc:
            QMessageBox.warning(self, APP, str(exc))

    def _log(self, msg: str):
        self.log.appendPlainText(msg)

    def _status(self, row: int, label: str):
        item = self.table.item(row, 2)
        if item:
            item.setText(label)

    def _start_next(self):
        if self.shutting_down or self.active is not None or not self.queue:
            return
        queued = self.queue.pop(0)
        if len(queued) >= 5:
            svc, url, row, target_dir, flat_mode = queued[:5]
        elif len(queued) == 4:
            svc, url, row, target_dir = queued
            flat_mode = self._is_flat_download()
        else:
            svc, url, row = queued
            root = self.choose_base()
            flat_mode = self._is_flat_download()
            target_dir = make_download_batch_dir(root) if flat_mode else (root / svc)
        threads = self._current_threads()
        ffmpeg_bin = executable('ffmpeg')
        spot_quality = str(self.spotify_quality.currentData() or 'm4a_raw')

        if svc == 'TIDAL':
            bin_name = 'tiddl'
        elif svc in ('Qobuz', 'Deezer'):
            bin_name = 'rip'
        elif svc in ('Bandcamp', 'SoundCloud', 'YouTube Music'):
            bin_name = 'yt-dlp' if executable('yt-dlp') else ('spotdl' if svc == 'YouTube Music' else 'yt-dlp')
        else:
            bin_name = 'spotdl'

        program = executable(bin_name)
        if not program:
            self._status(row, f'Faltando {bin_name}')
            if bin_name == 'rip':
                self._log(f'ERRO: {svc} requer streamrip (rip). Instale com: pip install streamrip e configure sua conta {svc}.')
            else:
                self._log(f'ERRO: {bin_name} não encontrado. Execute instalar.bat.')
            self._start_next()
            return
        try:
            root = self.choose_base()
            target_dir = Path(target_dir)
            target_dir.mkdir(parents=True, exist_ok=True)
            staging_dir = (target_dir / f'.staging_{svc}_{row}') if flat_mode else target_dir
            staging_dir.mkdir(parents=True, exist_ok=True)
            if svc == 'TIDAL':
                major = self.prepare_tiddl(root, program, music_dir=staging_dir, flat_mode=flat_mode)
                args = build_tiddl_download_args(
                    url, str(self.quality.currentData()), staging_dir, major, threads=threads, flat_mode=flat_mode
                )
            elif bin_name == 'rip':
                args = build_streamrip_download_args(url, staging_dir)
            elif bin_name == 'yt-dlp':
                args = build_ytdlp_download_args(url, svc, spot_quality, ffmpeg_bin, flat_mode=flat_mode)
            else:
                # Audio originates from online providers, NOT Spotify's lossless catalog.
                # Do not transcode to FLAC: encoding lossy sources as FLAC is misleading.
                args = build_spotdl_download_args(url, spot_quality, ffmpeg_bin, threads=threads, flat_mode=flat_mode)
            p = QProcess(self)
            p.setProgram(program)
            p.setArguments(args)
            p.setWorkingDirectory(str(staging_dir))
            p.setProcessChannelMode(QProcess.MergedChannels)
            p.setProcessEnvironment(self.make_process_env(svc))
            self.active = p
            self.active_row = row
            self.active_job_info = (svc, target_dir, staging_dir, time.time(), flat_mode)
            p.readyReadStandardOutput.connect(self._on_output)
            p.errorOccurred.connect(self._process_error)
            p.finished.connect(self._finished)
            self._status(row, 'Executando')
            self._update_playlist_status()
            self.progress.setRange(0, 0)
            if hasattr(self, 'bottom_progress'):
                self.bottom_progress.setRange(0, 0)
                self.bottom_title.setText(f'Baixando ({svc})...')
                self.bottom_sub.setText(str(target_dir))
                self.bottom_speed_pill.setText(f'{threads} conexões')
            if hasattr(self, 'right_track_title'):
                self.right_track_title.setText(f'Baixando via {svc}')
                self.right_track_meta.setText(f'Motor: {bin_name}\nPasta: {target_dir.name}\n{target_dir}')
            self._log(f'\n▶ {svc} ({bin_name}): {url}\n  Pasta de saída: {target_dir}')
            if svc == 'TIDAL' and not is_tidal_logged_in():
                self._log('  Aviso: nenhuma sessão TIDAL ativa encontrada. Se falhar, clique em "Token TIDAL".')
            elif svc == 'Spotify':
                self._log(f'  Modo rápido ({threads} conexões + preload): metadados e capas embutidos em todas as faixas.')
            p.start()
        except Exception as exc:
            self._status(row, 'Falha')
            self._log(f'ERRO: {exc}')
            self.active = None
            self._start_next()

    def _on_output(self):
        if self.active:
            data = bytes(self.active.readAllStandardOutput()).decode('utf-8', 'replace')
            # Avoid printing terminal control escape sequences in the GUI.
            data = ANSI.sub('', data).replace('\r', '\n')
            if data.strip():
                self._log(data.strip())

    def _process_error(self, error):
        if self.active is not None:
            self._log('Erro na execução: ' + self.active.errorString())

    def _finished(self, exit_code: int, exit_status):
        self._on_output()
        row = self.active_row
        job_info = getattr(self, 'active_job_info', None)
        self._status(row, 'Concluído' if exit_code == 0 else f'Falha (código {exit_code})')
        self._log(f'Processo encerrado com código {exit_code}.')
        recent: list[Path] = []
        if job_info:
            if len(job_info) == 5:
                svc, target_dir, staging_dir, started_at, flat_mode = job_info
            else:
                svc, target_dir, started_at = job_info
                staging_dir, flat_mode = target_dir, False

            if flat_mode and staging_dir != target_dir and staging_dir.exists():
                moved, embedded_cov = flatten_audio_batch(staging_dir, target_dir)
                recent = moved
                if moved:
                    self._log(f'  ✓ {len(moved)} faixa(s) reunida(s) solta(s) com metadados/capas em: {target_dir}')
                    if embedded_cov:
                        self._log(f'  ✓ Capa incorporada automaticamente em {embedded_cov} arquivo(s).')
                    self.last_download_dir = target_dir
                    if hasattr(self, 'open_last_btn'):
                        self.open_last_btn.setEnabled(True)
                        self.open_last_btn.setToolTip(str(target_dir))
            elif exit_code == 0:
                exts = {'.flac'} if svc in ('TIDAL', 'Qobuz', 'Deezer') else AUDIO_DOWNLOAD_EXTS
                recent = [f for f in target_dir.rglob('*') if f.is_file() and f.suffix.lower() in exts and f.stat().st_mtime >= started_at - 2]

            for f in recent[:10]:
                try:
                    title, fmt, qual, has_cov = flac_audit(f)
                    self._log(f'  ✓ {fmt}: {title} ({qual}, Capa: {has_cov})')
                except Exception:
                    pass
            if recent:
                try:
                    title, fmt, qual, has_cov = flac_audit(recent[-1])
                    if hasattr(self, 'right_track_title'):
                        self.right_track_title.setText(f'{len(recent)} música(s) em {target_dir.name}' if flat_mode else title)
                        self.right_track_meta.setText(f'{svc} • {fmt} • Capa: {has_cov}\n{qual}\n{target_dir}')
                    if hasattr(self, 'bottom_title'):
                        self.bottom_title.setText(f'Concluído ({len(recent)} faixas) → {target_dir.name}' if flat_mode else f'Concluído: {title}')
                        self.bottom_sub.setText(f'{target_dir}')
                except Exception:
                    pass
            self._refresh_deps()
        if self.active:
            self.active.deleteLater()
        self.active = None
        self.active_job_info = None
        self._update_playlist_status()
        self.progress.setRange(0, 100)
        self.progress.setValue(100 if exit_code == 0 else 0)
        if hasattr(self, 'bottom_progress'):
            self.bottom_progress.setRange(0, 100)
            self.bottom_progress.setValue(100 if exit_code == 0 else 0)
            if exit_code != 0 and not recent:
                self.bottom_title.setText(f'Falha no download (código {exit_code})')
        self._start_next()

    def cancel(self):
        if self.active:
            self._log('Cancelamento solicitado.')
            self.active.kill()
        else:
            self._log('Não há processo em execução.')

    def open_folder(self):
        try:
            path = self.choose_base()
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        except Exception as exc:
            QMessageBox.warning(self, APP, str(exc))

    def open_last_download_folder(self):
        try:
            target = self.last_download_dir if (self.last_download_dir and self.last_download_dir.exists()) else self.choose_base()
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
        except Exception as exc:
            QMessageBox.warning(self, APP, str(exc))

    def scan_library(self):
        try:
            root = self.choose_base()
            files = [p for p in root.rglob('*') if p.suffix.lower() in {'.flac', '.mp3', '.m4a', '.ogg', '.opus'}]
            if len(files) > 4000:
                files = files[:4000]
                self.summary.setText('Mostrando os 4.000 primeiros arquivos. Exporte ou separe a biblioteca para auditoria completa.')
            self.scan_rows.clear()
            self.files_table.setRowCount(0)
            self.album_cover.setPixmap(QPixmap())
            self.album_cover.setText('♪')
            good = 0
            for path in files:
                try:
                    title, fmt, quality, cover = flac_audit(path)
                    if fmt == 'FLAC':
                        good += 1
                except Exception:
                    title, fmt, quality, cover = path.stem, path.suffix[1:].upper(), 'Erro ao ler', '—'
                row = (title, fmt, quality, cover, str(path))
                self.scan_rows.append(row)
                r = self.files_table.rowCount()
                self.files_table.insertRow(r)
                for col, val in enumerate(row):
                    self.files_table.setItem(r, col, QTableWidgetItem(val))
            self.summary.setText(f'{len(files)} arquivo(s) analisado(s) | {good} FLAC com dados técnicos lidos. Conteúdo lossless não pode ser provado apenas por extensão.')
            self.filter_library()
        except Exception as exc:
            QMessageBox.warning(self, APP, 'Não foi possível analisar: ' + str(exc))

    def export_csv(self):
        if not self.scan_rows:
            QMessageBox.information(self, APP, 'Analise sua biblioteca antes de exportar.')
            return
        dest, _ = QFileDialog.getSaveFileName(self, 'Exportar biblioteca', str(self.base / 'auditoria-musicas.csv'), 'CSV (*.csv)')
        if dest:
            with open(dest, 'w', newline='', encoding='utf-8-sig') as f:
                w = csv.writer(f, delimiter=';')
                w.writerow(['Título', 'Formato', 'Qualidade', 'Capa', 'Arquivo'])
                w.writerows(self.scan_rows)
            QMessageBox.information(self, APP, 'Relatório exportado.')

    def closeEvent(self, event):
        if any(worker.isRunning() for worker in self.lidarr_threads):
            QMessageBox.information(self, APP, 'Existe uma consulta aos serviços em andamento. Aguarde a conclusão antes de fechar.')
            event.ignore()
            return
        if self.active and self.active.state() != QProcess.NotRunning:
            answer = QMessageBox.question(self, APP, 'Há uma tarefa em execução. Encerrar e cancelar o download?')
            if answer != QMessageBox.Yes:
                event.ignore()
                return
            self.shutting_down = True
            self.queue.clear()
            self.active.kill()
            self.active.waitForFinished(1500)
        event.accept()


def main():
    # Teste de empacotamento: carrega dependências sem iniciar a janela.
    if len(sys.argv) == 2 and sys.argv[1] == '--build-check':
        from PySide6.QtCore import qVersion
        # PyInstaller --windowed pode deixar stdout=None.
        if sys.stdout is not None:
            print(f'Music Library Manager - Qt {qVersion()} - importacoes OK', flush=True)
        return
    # Prioriza ferramentas auxiliares colocadas ao lado do EXE pelo instalador.
    if getattr(sys, 'frozen', False):
        binary_folder = str(Path(sys.executable).resolve().parent)
        os.environ['PATH'] = binary_folder + os.pathsep + os.environ.get('PATH', '')
    app = QApplication(sys.argv)
    app.setStyle('Fusion')
    app.setStyleSheet(QSS)
    app.setApplicationName(APP)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == '__main__':
    main()
