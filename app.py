"""Music Library Manager — Desktop downloader for TIDAL FLAC and Spotify/Web playlists."""
from __future__ import annotations

import base64
from datetime import datetime
import hashlib
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen


from PySide6.QtCore import (
    Property, QAbstractNativeEventFilter, QEasingCurve, QEvent, QObject, QPointF, QProcess,
    QPropertyAnimation, QRect, QRectF, QSettings, QSize, Qt, QThread, QTimer, QUrl, Signal,
)
from PySide6.QtGui import (
    QColor, QDesktopServices, QIcon, QImage, QKeySequence, QLinearGradient, QPainter, QPainterPath,
    QPalette, QPen, QPixmap, QPolygonF, QRadialGradient, QShortcut,
)
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QFrame,
    QGraphicsDropShadowEffect, QGraphicsOpacityEffect,
    QGridLayout, QHBoxLayout, QInputDialog, QLayout, QSizePolicy, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QRadioButton,
    QSlider, QStackedWidget, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget, QHeaderView, QScrollArea, QAbstractItemView,
)

from audio_engine import (
    DownloadCache,
    EQ_PRESETS,
    _get_pooled_session,
    apply_replaygain,
    copy_files_to_mtp,
    export_compact_copy,
    extract_embedded_cover_bytes,
    extract_local_track_credits,
    extract_lyrics_to_lrc,
    fetch_curated_discovery_playlist,
    fetch_lyrics_online,
    fetch_playlist_preview,
    fetch_similar_tracks_for_seeds,
    fetch_tidal_page_feed,
    fetch_tidal_track_credits,
    fetch_tidal_user_playlists,
    list_mtp_subfolders,
    list_mtp_targets,
    log_perf,
    match_tracks_to_tidal_flac,
    parse_progress_line,
    render_ffmpeg_eq_temp,
    search_tidal_v2_tracks,
    spectral_lossless_check,
    write_poweramp_m3u8,
)
from library_tools import LibraryIndex, analyze_library, plan_downloads, quarantine_files, redact_secrets
from track_metadata import format_duration, missing_fields, read_track_metadata, recover_file_metadata
import ui_motion
import ui_qol
from playback_engine import (
    LoudnessCache, SleepTimer, SPEED_STEPS, StallGuard, clamp_gains, combine_filters, crossfade_gains,
    crossfade_start_ms, effective_fade_ms, eq_filter, loudnorm_cmd, next_index, normalization_gain,
    parse_loudnorm, pitch_filter,
)
from play_history import PlayHistory
from spotify_web import SpotifyClient, authorize_url, build_daily_mixes, pkce_pair, wait_for_callback
from lyrics_extras import needs_romanization, romanize, translate_lines
from lyrics_engine import LyricsCache, LyricsClock, active_index, format_offset, parse_lyrics, track_cache_key
from playlist_api import can_submit_url
from tidal_engine import (
    download_tidal_resource_native,
    download_ytdlp_native,
    fetch_tidal_online_stream_url,
    preload_engine_modules,
)

EQ_PRESETS.setdefault('custom', ('Personalizado (5 bandas)', ''))

APP = 'Zero Music'
APP_ID = 'ZeroMusic'
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
AUDIO_DOWNLOAD_EXTS = frozenset({'.flac', '.m4a', '.opus', '.mp3', '.ogg', '.wav'})
DEFAULT_THREADS = 8
# OAuth2 device-flow credentials (4N3n... unlocks 16-bit LOSSLESS FLAC across full TIDAL catalog)
DEFAULT_TIDAL_AUTH_B64 = 'NE4zbjZRMXg5NUxMNUs3cDtvS09YZkpXMzcxY1g2eGFaMFB5aGdHTkJkTkxsQlpkNEFLS1lvdWdNamlrPQ=='
LEGACY_HIRES_TIDAL_AUTH_B64 = 'ZlgySnhkbW50WldLMGl4VDsxTm45QWZEQWp4cmdKRkpiS05XTGVBeUtHVkdtSU51WFBQTEhWWEF2eEFnPQ=='
PKCE_TIDAL_AUTH_B64 = 'NkJEU1JkcEs5aHFFQlRnVTt4ZXVQbVk3bmJwWjlJSWJMQWNROTNzaGthMVZOaGVVQXFONkljc3pqVEc4PQ=='
PKCE_REDIRECT_URI = 'https://tidal.com/android/login/auth'

SPOTIFY_QUALITIES = {
    'm4a_raw': ('m4a', 'disable', 'M4A / AAC Original (máxima qualidade sem recodificar)'),
    'opus_raw': ('opus', 'disable', 'Opus Original (máxima eficiência do YouTube Music)'),
    'mp3_320': ('mp3', '320k', 'MP3 320 kbps (compatível com qualquer aparelho)'),
    'mp3_watch': ('mp3', '256k', '⌚ MP3 Relógio / Universal (256 kbps • Huawei Fit 5)'),
    'tidal_flac': ('m4a', 'disable', '💎 Converter p/ TIDAL FLAC (requer Token TIDAL)'),
}

RENAME_PRESETS = {
    'flat_artist': 'Artista - Título (pasta única p/ celular)',
    'flat_numbered': '01 - Artista - Título (preservar ordem da playlist)',
    'organized': 'Artista / Álbum / 01 - Título (biblioteca no PC)',
}

TAB_DOWNLOADS = 0
TAB_HISTORY = 1
TAB_LIBRARY = 2
TAB_SETTINGS = 3
TAB_EXPLORE = 4
TAB_NOW_PLAYING = 5
TAB_HOME = 6
TAB_RADIO = 7


def normalize_tidal_url(url: str) -> str:
    """Normalize TIDAL URLs (tidal.com/browse/... -> listen.tidal.com/...) for tiddl."""
    parts = urlsplit(url.strip())
    segs = [s for s in parts.path.split('/') if s]
    if segs and segs[0].lower() in ('browse', 'view'):
        segs = segs[1:]
    if len(segs) >= 2 and segs[0].lower() in ('track', 'album', 'playlist', 'artist', 'mix', 'video'):
        return f'https://listen.tidal.com/{segs[0].lower()}/{segs[1]}'
    return f'{parts.scheme or "https"}://{parts.netloc}{parts.path}'


def detect_tiddl_major(tiddl_bin: str | None = None) -> int:
    """Return installed tiddl major version (2 or 3). Defaults to 2 when unknown."""
    try:
        from importlib import metadata as importlib_metadata
        ver = importlib_metadata.version('tiddl')
        return int(ver.split('.', 1)[0])
    except Exception:
        pass
    bin_path = tiddl_bin or executable('tiddl')
    if bin_path:
        try:
            proc = subprocess.run([bin_path, '--version'], capture_output=True, text=True, timeout=6, errors='replace', creationflags=NO_WINDOW)
            m = re.search(r'(\d+)\.\d+', (proc.stdout or '') + (proc.stderr or ''))
            if m:
                return int(m.group(1))
        except Exception:
            pass
    return 2


def _decode_jwt_claims(token: str) -> dict:
    """Best-effort decode of JWT payload without verification to extract uid/cc/exp."""
    parts = token.strip().split('.')
    if len(parts) != 3:
        return {}
    try:
        padded = parts[1] + '=' * (-len(parts[1]) % 4)
        raw = base64.urlsafe_b64decode(padded.encode('ascii'))
        data = json.loads(raw.decode('utf-8', 'replace'))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def read_tidal_token_info(config_dir: Path | None = None) -> dict:
    """Inspect isolated and user tiddl auth files without printing secrets."""
    candidates: list[Path] = []
    if config_dir is not None:
        candidates.extend([config_dir / 'tiddl.json', config_dir / 'auth.json'])
    else:
        candidates.extend([
            app_data() / 'tiddl' / 'tiddl.json',
            app_data() / 'tiddl' / 'auth.json',
            Path.home() / 'tiddl.json',
            Path.home() / '.config' / 'tiddl' / 'auth.json',
        ])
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
                claims = _decode_jwt_claims(token)
                hires_tok = str(auth.get('hires_token') or '').strip()
                cid_num = claims.get('cid')
                # cid 13319 (legacy Android Automotive HiRes) alone downgrades 16-bit LOSSLESS tracks to HIGH/M4A
                lossless_16_blocked = (cid_num == 13319) and not hires_tok
                return {
                    'connected': True,
                    'token': token,
                    'refresh_token': str(auth.get('refresh_token') or '').strip(),
                    'expires': int(auth.get('expires') or auth.get('expires_at') or claims.get('exp') or 0),
                    'user_id': str(auth.get('user_id') or claims.get('uid') or '').strip(),
                    'country_code': str(auth.get('country_code') or claims.get('cc') or '').strip().upper(),
                    'cid': cid_num,
                    'hires_token': hires_tok,
                    'hires_refresh_token': str(auth.get('hires_refresh_token') or '').strip(),
                    'hires_expires': int(auth.get('hires_expires') or 0),
                    'lossless_16_blocked': lossless_16_blocked,
                    'source': str(candidate),
                }
        except Exception:
            continue
    return {
        'connected': False, 'token': '', 'refresh_token': '', 'expires': 0, 'user_id': '',
        'country_code': '', 'cid': None, 'hires_token': '', 'hires_refresh_token': '',
        'hires_expires': 0, 'lossless_16_blocked': False, 'source': '',
    }


def is_tidal_logged_in(config_dir: Path | None = None) -> bool:
    """Return True when an isolated or user tiddl auth token file has a non-empty token."""
    return bool(read_tidal_token_info(config_dir).get('connected'))


def parse_tidal_token_payload(raw_text: str) -> dict:
    """Parse either a raw Bearer/access token (with optional JWT claims) or pasted JSON."""
    raw = raw_text.strip().strip('"\'')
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
        token = str(auth.get('token') or auth.get('access_token') or '').strip().strip('"\'.')
        if not token:
            raise ValueError('O JSON informado não contém o campo "token" / "access_token".')
        if token.lower().startswith('bearer '):
            token = token[7:].strip()
        claims = _decode_jwt_claims(token)
        return {
            'token': token,
            'refresh_token': str(auth.get('refresh_token') or '').strip(),
            'expires': int(auth.get('expires') or auth.get('expires_at') or claims.get('exp') or 0),
            'user_id': str(auth.get('user_id') or claims.get('uid') or '').strip(),
            'country_code': str(auth.get('country_code') or claims.get('cc') or '').strip().upper(),
        }
    if raw.lower().startswith('bearer '):
        raw = raw[7:].strip()
    # Users occasionally copy a trailing period when selecting from text/logs.
    if raw.count('.') >= 3 and raw.endswith('.'):
        raw = raw[:-1]
    elif raw.endswith('.') and raw.count('.') == 1:
        raw = raw[:-1]
    if len(raw) < 16 or any(ch.isspace() for ch in raw):
        raise ValueError('Token TIDAL inválido. Cole o token completo (sem espaços) ou o JSON do auth.json/tiddl.json.')
    claims = _decode_jwt_claims(raw)
    return {
        'token': raw,
        'refresh_token': '',
        'expires': int(claims.get('exp') or 0),
        'user_id': str(claims.get('uid') or '').strip(),
        'country_code': str(claims.get('cc') or '').strip().upper(),
    }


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


def _tidal_oauth_credentials(custom_auth: str = '') -> tuple[str, str]:
    raw = custom_auth.strip() or os.environ.get('TIDDL_AUTH', '').strip() or get_tiddl_auth_client()
    if raw and ';' in raw:
        cid, csec = raw.split(';', 1)
        return cid.strip(), csec.strip()
    cid, csec = base64.b64decode(DEFAULT_TIDAL_AUTH_B64).decode('ascii').split(';', 1)
    return cid, csec


def tidal_device_authorize(custom_auth: str = '', timeout: int = 12) -> dict:
    """Start TIDAL OAuth2 Device Flow directly over HTTPS (works inside frozen EXE too)."""
    cid, _ = _tidal_oauth_credentials(custom_auth)
    body = urlencode({'client_id': cid, 'scope': 'r_usr+w_usr+w_sub'}).encode('utf-8')
    req = Request(
        'https://auth.tidal.com/v1/oauth2/device_authorization',
        data=body,
        headers={'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json'},
        method='POST',
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8', 'replace'))
    except HTTPError as exc:
        detail = exc.read().decode('utf-8', 'replace')
        raise ValueError(f'TIDAL OAuth HTTP {exc.code}: {detail}') from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ValueError(f'Falha de rede ao iniciar login TIDAL: {exc}') from exc


def tidal_poll_device_token(device_code: str, custom_auth: str = '', timeout: int = 12) -> dict | None:
    """Poll TIDAL OAuth2 token endpoint once; returns token dict or None while authorization_pending."""
    cid, csec = _tidal_oauth_credentials(custom_auth)
    basic = base64.b64encode(f'{cid}:{csec}'.encode('utf-8')).decode('ascii')
    body = urlencode({
        'client_id': cid,
        'device_code': device_code,
        'grant_type': 'urn:ietf:params:oauth:grant-type:device_code',
        'scope': 'r_usr+w_usr+w_sub',
    }).encode('utf-8')
    req = Request(
        'https://auth.tidal.com/v1/oauth2/token',
        data=body,
        headers={
            'Content-Type': 'application/x-www-form-urlencoded',
            'Accept': 'application/json',
            'Authorization': f'Basic {basic}',
        },
        method='POST',
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8', 'replace'))
    except HTTPError as exc:
        raw = exc.read().decode('utf-8', 'replace')
        try:
            err = json.loads(raw)
        except ValueError:
            err = {}
        if err.get('error') in ('authorization_pending', 'slow_down'):
            return None
        raise ValueError(err.get('error_description') or err.get('error') or f'TIDAL OAuth HTTP {exc.code}') from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ValueError(f'Erro de conexão durante autorização TIDAL: {exc}') from exc


def _decode_auth_b64(b64_str: str) -> tuple[str, str]:
    cid, csec = base64.b64decode(b64_str).decode('ascii').split(';', 1)
    return cid, csec


def tidal_pkce_start() -> dict:
    """Create a TIDAL PKCE authorization URL (unlocks BOTH 16-bit LOSSLESS and 24-bit HI_RES_LOSSLESS)."""
    cid_pkce, _ = _decode_auth_b64(PKCE_TIDAL_AUTH_B64)
    cv = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b'=').decode('ascii')
    cc = base64.urlsafe_b64encode(hashlib.sha256(cv.encode('ascii')).digest()).rstrip(b'=').decode('ascii')
    cuk = secrets.token_hex(8)
    url = 'https://login.tidal.com/authorize?' + urlencode({
        'response_type': 'code',
        'redirect_uri': PKCE_REDIRECT_URI,
        'client_id': cid_pkce,
        'lang': 'EN',
        'appMode': 'android',
        'client_unique_key': cuk,
        'code_challenge': cc,
        'code_challenge_method': 'S256',
        'restrict_signup': 'true',
    })
    return {'url': url, 'code_verifier': cv, 'client_unique_key': cuk}


def tidal_pkce_exchange(redirect_url: str, code_verifier: str, client_unique_key: str, timeout: int = 12) -> dict:
    """Exchange a pasted TIDAL PKCE redirect URL (?code=...) for a full 16+24-bit token dict."""
    qs = parse_qs(urlsplit(redirect_url.strip()).query)
    code = (qs.get('code') or [''])[0].strip()
    if not code:
        raise ValueError('Cole a URL completa de redirecionamento do TIDAL contendo "?code=...".')
    cid_pkce, csec_pkce = _decode_auth_b64(PKCE_TIDAL_AUTH_B64)
    body = urlencode({
        'code': code,
        'client_id': cid_pkce,
        'grant_type': 'authorization_code',
        'redirect_uri': PKCE_REDIRECT_URI,
        'scope': 'r_usr+w_usr+w_sub',
        'code_verifier': code_verifier,
        'client_unique_key': client_unique_key,
    }).encode('utf-8')
    basic = base64.b64encode(f'{cid_pkce}:{csec_pkce}'.encode('utf-8')).decode('ascii')
    req = Request(
        'https://auth.tidal.com/v1/oauth2/token',
        data=body,
        headers={
            'Content-Type': 'application/x-www-form-urlencoded',
            'Accept': 'application/json',
            'Authorization': f'Basic {basic}',
        },
        method='POST',
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8', 'replace'))
    except HTTPError as exc:
        raise ValueError(f'Falha no login PKCE (HTTP {exc.code}): {exc.read().decode("utf-8", "replace")[:200]}') from exc


def tidal_refresh_token(refresh_token: str, custom_auth: str = '', timeout: int = 12, cid_hint: int | None = None) -> dict:
    """Refresh an expiring TIDAL OAuth2 access token using refresh_token."""
    if custom_auth:
        pairs = [_tidal_oauth_credentials(custom_auth)]
    elif cid_hint == 13319:
        pairs = [_decode_auth_b64(LEGACY_HIRES_TIDAL_AUTH_B64)]
    else:
        pairs = [_tidal_oauth_credentials(''), _decode_auth_b64(PKCE_TIDAL_AUTH_B64), _decode_auth_b64(LEGACY_HIRES_TIDAL_AUTH_B64)]
    last_exc = None
    for cid, csec in pairs:
        basic = base64.b64encode(f'{cid}:{csec}'.encode('utf-8')).decode('ascii')
        body = urlencode({
            'client_id': cid,
            'refresh_token': refresh_token.strip(),
            'grant_type': 'refresh_token',
            'scope': 'r_usr+w_usr+w_sub',
        }).encode('utf-8')
        req = Request(
            'https://auth.tidal.com/v1/oauth2/token',
            data=body,
            headers={
                'Content-Type': 'application/x-www-form-urlencoded',
                'Accept': 'application/json',
                'Authorization': f'Basic {basic}',
            },
            method='POST',
        )
        try:
            with urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode('utf-8', 'replace'))
        except Exception as exc:
            last_exc = exc
    raise last_exc or ValueError('Falha ao atualizar token TIDAL.')


def refresh_tidal_token_if_needed(config_dir: Path | None = None, music_dir: Path | None = None) -> dict:
    """Silently refresh TIDAL primary and companion tokens if <24h remain and refresh_token is available."""
    info = read_tidal_token_info(config_dir)
    if not info.get('connected'):
        return info
    now_ts = int(time.time())
    exp = int(info.get('expires') or 0)
    ref = str(info.get('refresh_token') or '').strip()
    changed = False
    new_tok, new_ref, new_exp = info['token'], ref, exp
    if exp > 0 and ref and (exp - now_ts) < 300:
        try:
            tok = tidal_refresh_token(ref, cid_hint=info.get('cid'))
            if tok.get('access_token'):
                new_tok = str(tok['access_token'])
                new_ref = str(tok.get('refresh_token') or ref)
                new_exp = now_ts + int(tok.get('expires_in') or 3600)
                changed = True
        except Exception:
            pass
    href = str(info.get('hires_refresh_token') or '').strip()
    hexp = int(info.get('hires_expires') or 0)
    htok = str(info.get('hires_token') or '').strip()
    if htok and href and hexp > 0 and (hexp - now_ts) < 300:
        try:
            ht = tidal_refresh_token(href, cid_hint=13319)
            if ht.get('access_token'):
                htok = str(ht['access_token'])
                href = str(ht.get('refresh_token') or href)
                hexp = now_ts + int(ht.get('expires_in') or 3600)
                changed = True
        except Exception:
            pass
    if changed:
        save_tidal_token(
            config_dir or (app_data() / 'tiddl'),
            music_dir or (Path.home() / 'Music' / 'Music Library Manager'),
            new_tok, new_ref, info.get('user_id') or '', info.get('country_code') or 'BR', new_exp,
            hires_token=htok, hires_refresh_token=href, hires_expires=hexp,
        )
        return read_tidal_token_info(config_dir)
    return info


def token_expiry_summary(info: dict) -> tuple[str, bool]:
    """Return (short_label, is_expiring_soon) for a TIDAL token info dict."""
    exp = int(info.get('expires') or 0)
    if exp <= 0:
        return 'ativo', False
    rem = exp - int(time.time())
    if rem <= 0:
        return 'expirado', True
    if rem < 86400:
        hrs = max(1, rem // 3600)
        return f'expira em {hrs}h', True
    days = rem // 86400
    return f'{days}d restantes', False


def save_tidal_token(config_dir: Path, music_dir: Path, access_token: str, refresh_token: str = '',
                     user_id: str = '', country_code: str = '', expires: int = 0,
                     quality: str = 'max', covers: bool = True, threads: int = DEFAULT_THREADS,
                     hires_token: str = '', hires_refresh_token: str = '', hires_expires: int = 0) -> dict:
    """Persist TIDAL token atomically for both tiddl 2.x (tiddl.json) and tiddl 3.x (auth.json), preserving companion HiRes token."""
    token = access_token.strip()
    if token.lower().startswith('bearer '):
        token = token[7:].strip()
    if not token:
        raise ValueError('Token TIDAL vazio.')
    claims = _decode_jwt_claims(token)
    config_dir.mkdir(parents=True, exist_ok=True)
    music_dir.mkdir(parents=True, exist_ok=True)
    exp = int(expires or claims.get('exp') or 0)
    if exp <= 0:
        exp = int(time.time()) + (604800 if not refresh_token.strip() else 3600)
    uid = str(user_id or claims.get('uid') or '').strip()
    cc = str(country_code or claims.get('cc') or 'US').strip().upper() or 'US'

    prev_info = read_tidal_token_info(config_dir)
    if not hires_token and claims.get('cid') != 13319:
        if prev_info.get('cid') == 13319 and prev_info.get('token'):
            hires_token = str(prev_info['token'])
            hires_refresh_token = str(prev_info.get('refresh_token') or '')
            hires_expires = int(prev_info.get('expires') or 0)
        elif prev_info.get('hires_token'):
            hires_token = str(prev_info['hires_token'])
            hires_refresh_token = str(prev_info.get('hires_refresh_token') or '')
            hires_expires = int(prev_info.get('hires_expires') or 0)

    auth_v2 = {
        'token': token,
        'refresh_token': refresh_token.strip(),
        'expires': exp,
        'user_id': uid,
        'country_code': cc,
    }
    if hires_token:
        auth_v2['hires_token'] = hires_token
        auth_v2['hires_refresh_token'] = hires_refresh_token
        auth_v2['hires_expires'] = hires_expires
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
    if hires_token:
        auth_v3['hires_token'] = hires_token
        auth_v3['hires_refresh_token'] = hires_refresh_token
        auth_v3['hires_expires'] = hires_expires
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
    """Map UI TIDAL quality ('max', 'high', 'normal') to the active tiddl CLI token."""
    q = (quality or 'max').strip().lower()
    if q in ('max', 'master'):
        return 'max' if major >= 3 else 'master'
    if q in ('high', 'normal', 'low'):
        return q
    return 'high'


def toml_q(path: Path | str) -> str:
    return json.dumps(str(path), ensure_ascii=False)


def app_data() -> Path:
    base = Path(os.environ.get('APPDATA', str(Path.home() / '.config')))
    path = base / APP_ID
    path.mkdir(parents=True, exist_ok=True)
    legacy = base / 'MusicLibraryManager'
    if legacy.is_dir() and legacy != path:
        for rel in ('tiddl/tiddl.json', 'tiddl/auth.json', 'tiddl/config.toml', 'download_history.json', 'download_cache.json'):
            src_f = legacy / rel
            dst_f = path / rel
            if src_f.is_file() and not dst_f.exists():
                try:
                    dst_f.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_f, dst_f)
                except OSError:
                    pass
    return path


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


def repair_flac_container_if_needed(audio_path: Path, ffmpeg_bin: str | None = None) -> bool:
    """Unwrap ISO BMFF / MP4-wrapped FLAC streams (ftypiso8) into native fLaC without re-encoding."""
    if audio_path.suffix.lower() != '.flac' or not audio_path.is_file():
        return False
    try:
        head = audio_path.read_bytes()[:4]
    except OSError:
        return False
    if head == b'fLaC':
        return False
    ffmpeg = ffmpeg_bin or executable('ffmpeg')
    if not ffmpeg:
        return False
    tmp = audio_path.with_name(f'.unwrap_{audio_path.stem}.flac')
    ok = False
    for codec_args in (['-c:a', 'copy'], ['-c:a', 'flac']):
        res = subprocess.run(
            [ffmpeg, '-y', '-v', 'error', '-i', str(audio_path), '-vn', *codec_args, '-f', 'flac', str(tmp)],
            capture_output=True,
            creationflags=NO_WINDOW,
        )
        if res.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
            ok = True
            break
    if ok:
        tmp.replace(audio_path)
        return True
    if tmp.exists():
        tmp.unlink(missing_ok=True)
    return False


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
            repair_flac_container_if_needed(audio_path)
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
    """Move all downloaded audio files directly into target_dir (flat), repairing containers & covers."""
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
        repair_flac_container_if_needed(src)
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
        moved_ok = False
        for attempt in range(4):
            try:
                shutil.move(str(src), str(dest))
                moved_ok = True
                break
            except (PermissionError, OSError):
                if attempt < 3:
                    time.sleep(0.08)
        if not moved_ok:
            try:
                shutil.copy2(str(src), str(dest))
                try:
                    src.unlink(missing_ok=True)
                except OSError:
                    pass
                moved_ok = dest.is_file() and dest.stat().st_size > 0
            except OSError:
                pass
        if moved_ok:
            moved.append(dest)
    shutil.rmtree(staging_dir, ignore_errors=True)
    return moved, embedded


def write_tiddl_config(config_dir: Path, music_dir: Path, quality: str, covers: bool,
                       major: int | None = None, threads: int = DEFAULT_THREADS,
                       flat_mode: bool = False, rename_preset: str = '') -> None:
    """Write an isolated, app-specific tiddl config (v3 config.toml or v2 tiddl.json)."""
    config_dir.mkdir(parents=True, exist_ok=True)
    music_dir.mkdir(parents=True, exist_ok=True)
    if major is None:
        major = detect_tiddl_major()
    threads = max(1, min(int(threads or DEFAULT_THREADS), 16))
    cli_quality = tiddl_quality_arg(quality, major)
    preset = rename_preset or ('flat_numbered' if flat_mode else 'organized')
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
        # Use {artist} instead of {album_artist} so single tracks never format a leading '/' (C:\ on Windows).
        if preset == 'flat_artist':
            tpl = {
                'track': '{artist} - {title}',
                'video': '{artist} - {title}',
                'album': '{artist} - {title}',
                'playlist': '{artist} - {title}',
            }
        elif preset == 'flat_numbered' or flat_mode:
            tpl = {
                'track': '{artist} - {title}',
                'video': '{artist} - {title}',
                'album': '{number:02d}. {artist} - {title}',
                'playlist': '{playlist_number:02d}. {artist} - {title}',
            }
        else:
            tpl = {
                'track': '{artist}/{album}/{number:02d}. {title}',
                'video': '{artist} - {title}',
                'album': '{artist}/{album}/{number:02d}. {title}',
                'playlist': '{playlist}/{playlist_number:02d}. {artist} - {title}',
            }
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
default = "{item.artist}/{album.title}/{item.number:02d} - {item.title}"
track = "{item.artist}/{album.title}/{item.number:02d} - {item.title}"
album = "{item.artist}/{album.title}/{item.number:02d} - {item.title}"
playlist = "{playlist.title}/{playlist.index} - {item.artist} - {item.title}"
mix = "Mixes/{mix_id}/{item.artist} - {item.title}"
'''
    cfg = f'''# Configuração gerenciada pelo Music Library Manager.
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
                               threads: int = DEFAULT_THREADS, flat_mode: bool = False,
                               rename_preset: str = '') -> list[str]:
    """Build high-speed, multi-source spotDL CLI arguments (embeds metadata + cover; never transcodes to FLAC)."""
    fmt, bitrate, _ = SPOTIFY_QUALITIES.get(quality_key, SPOTIFY_QUALITIES['m4a_raw'])
    threads = max(1, min(int(threads or DEFAULT_THREADS), 16))
    preset = rename_preset or ('flat_artist' if flat_mode else 'organized')
    if preset == 'flat_numbered':
        out_tpl = '{list-position} - {artists} - {title}.{output-ext}'
    elif preset == 'flat_artist' or flat_mode:
        out_tpl = '{artists} - {title}.{output-ext}'
    else:
        out_tpl = '{artist}/{album}/{track-number} - {title}.{output-ext}'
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
                              ffmpeg_path: str | None = None, flat_mode: bool = False,
                              rename_preset: str = '') -> list[str]:
    """Build high-speed yt-dlp CLI arguments with embedded metadata + JPG cover art."""
    preset = rename_preset or ('flat_artist' if flat_mode else 'organized')
    if preset == 'flat_numbered':
        out_tpl = '%(playlist_index,track_number)02d - %(artist,uploader)s - %(title)s.%(ext)s'
    elif preset == 'flat_artist' or flat_mode:
        out_tpl = '%(artist,uploader)s - %(title)s.%(ext)s'
    else:
        out_tpl = '%(uploader,artist)s/%(album,playlist_title)s/%(playlist_index,track_number)02d - %(title)s.%(ext)s'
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
    return ['-f', str(music_dir), '-q', '4', 'url', url]


_EXE_CACHE: dict[str, tuple[str | None, float]] = {}
_FILE_AUDIT_CACHE: dict[str, tuple[int, int, tuple, object]] = {}


def clear_executable_cache() -> None:
    """Clear cached binary path lookups (used when Settings re-checks installed tools)."""
    _EXE_CACHE.clear()


def executable(name: str) -> str | None:
    """Prefer bundled/venv executables cleanly with in-memory path caching."""
    now = time.monotonic()
    cached = _EXE_CACHE.get(name)
    if cached is not None:
        val, ts = cached
        if val is not None or (now - ts) < 10.0:
            return val
    py_dir = Path(sys.executable).resolve().parent
    app_dir = Path(__file__).resolve().parent
    meipass = getattr(sys, '_MEIPASS', '')
    possible_dirs = [
        py_dir,
        py_dir / '_internal',
        *([Path(meipass)] if meipass else []),
        py_dir / '.venv' / 'Scripts',
        py_dir.parent / '.venv' / 'Scripts',
        app_dir,
        app_dir / '.venv' / 'Scripts',
    ]
    found: str | None = None
    for root in possible_dirs:
        for filename in [f'{name}.exe', name]:
            candidate = root / filename
            if candidate.exists():
                found = str(candidate)
                break
        if found:
            break
    if found is None:
        found = shutil.which(name)
    _EXE_CACHE[name] = (found, now)
    return found


def _ffprobe_audit(filepath: Path) -> tuple[str, str, str, str] | None:
    ffp = executable('ffprobe')
    if not ffp or not filepath.is_file():
        return None
    try:
        res = subprocess.run(
            [ffp, '-v', 'error', '-show_format', '-show_streams', '-of', 'json', str(filepath)],
            capture_output=True, text=True, timeout=8, errors='replace', creationflags=NO_WINDOW,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        info = json.loads(res.stdout)
    except Exception:
        return None
    streams = info.get('streams') or []
    fmt_info = info.get('format') or {}
    tags = {str(k).lower(): v for k, v in (fmt_info.get('tags') or {}).items()}
    audio_stream = next((s for s in streams if s.get('codec_type') == 'audio'), None)
    if not audio_stream:
        return None
    has_pic = any(
        s.get('codec_type') == 'video' and ((s.get('disposition') or {}).get('attached_pic') == 1 or s.get('codec_name') in ('mjpeg', 'png'))
        for s in streams
    )
    codec = str(audio_stream.get('codec_name') or filepath.suffix.lstrip('.')).upper()
    title = str(tags.get('title') or filepath.stem)
    sr = int(audio_stream.get('sample_rate') or 0)
    bits = int(audio_stream.get('bits_per_raw_sample') or audio_stream.get('bits_per_sample') or 0)
    if bits <= 0:
        sfmt = str(audio_stream.get('sample_fmt') or '')
        if '32' in sfmt:
            bits = 24
        elif '16' in sfmt:
            bits = 16
    if codec == 'FLAC' and sr > 0:
        bits_label = f'{bits} bits' if bits > 0 else 'FLAC'
        return title, 'FLAC', f'{bits_label} / {sr / 1000:g} kHz', ('Sim' if has_pic else 'Não')
    br = int(audio_stream.get('bit_rate') or fmt_info.get('bit_rate') or 0)
    if br > 0:
        qual = f'~{round(br / 1000)} kbps' + (f' • {sr / 1000:g} kHz' if sr else '')
    elif sr > 0:
        qual = f'{sr / 1000:g} kHz'
    else:
        qual = 'Qualidade padrão'
    return title, codec, qual, ('Sim' if has_pic else 'Não')


def flac_audit(filepath: Path) -> tuple[str, str, str, str]:
    """Return display title, format, actual signal parameters and cover flag (with ffprobe fallback)."""
    ext = filepath.suffix.lower()
    if ext not in AUDIO_DOWNLOAD_EXTS:
        raise ValueError('Extensão não compatível')
    if ext == '.flac':
        try:
            from mutagen.flac import FLAC
            data = FLAC(filepath)
            title = (data.get('title') or [filepath.stem])[0]
            return (
                str(title),
                'FLAC',
                f'{data.info.bits_per_sample} bits / {data.info.sample_rate / 1000:g} kHz',
                ('Sim' if data.pictures else 'Não'),
            )
        except Exception:
            probed = _ffprobe_audit(filepath)
            if probed:
                return probed
            raise
    try:
        from mutagen import File
        data = File(filepath)
        easy = File(filepath, easy=True)
        codec = ext[1:].upper()
        rate = getattr(getattr(data, 'info', None), 'bitrate', 0)
        sr = getattr(getattr(data, 'info', None), 'sample_rate', 0)
        if rate:
            quality = f'~{round(rate / 1000)} kbps' + (f' • {sr / 1000:g} kHz' if sr else ' (lossy)')
        else:
            probed = _ffprobe_audit(filepath)
            if probed:
                return probed
            quality = 'Qualidade não verificada'
        cover = 'Não'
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
    except Exception:
        probed = _ffprobe_audit(filepath)
        if probed:
            return probed
        raise


def track_artist_album(filepath: Path) -> tuple[str, str]:
    """Read artist and album tags safely from any audio file."""
    try:
        from mutagen import File
        easy = File(filepath, easy=True)
        if easy:
            art = str((easy.get('artist') or easy.get('albumartist') or [''])[0]).strip()
            alb = str((easy.get('album') or [''])[0]).strip()
            if art or alb:
                return art, alb
    except Exception:
        pass
    return '', ''


def load_download_history(path: Path | None = None) -> list[dict]:
    target = path or (app_data() / 'download_history.json')
    if not target.is_file():
        return []
    try:
        data = json.loads(target.read_text(encoding='utf-8'))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def append_download_history(entry: dict, path: Path | None = None) -> list[dict]:
    target = path or (app_data() / 'download_history.json')
    target.parent.mkdir(parents=True, exist_ok=True)
    items = load_download_history(target)
    items.insert(0, entry)
    items = items[:200]
    tmp = target.with_suffix('.tmp')
    tmp.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding='utf-8')
    tmp.replace(target)
    return items


def clear_download_history(path: Path | None = None) -> None:
    target = path or (app_data() / 'download_history.json')
    if target.is_file():
        target.unlink(missing_ok=True)


# Identidade Black & Gold Glass (paleta oficial do Zero Music)
C_BG = '#080808'
C_BG2 = '#101010'
C_CARD = '#171717'
C_ELEV = '#202020'
C_GOLD = '#D4AF37'
C_GOLD_LIGHT = '#F5D76E'
C_GOLD_DARK = '#8C6A18'
C_TEXT = '#F2F0E8'
C_TEXT2 = '#929292'
C_GLASS_BORDER = 'rgba(255,255,255,0.08)'

QSS = '''
QWidget { background: transparent; color: #F2F0E8; font-family: "Segoe UI Variable Text", "Segoe UI"; font-size: 12px; }
QMainWindow, QDialog { background: #080808; }
QWidget#shell { background: qradialgradient(cx:0.12, cy:0.0, radius:1.15, fx:0.12, fy:0.0, stop:0 #17130a, stop:0.38 #0b0a08, stop:1 #080808); }
QFrame#topbar { background: transparent; border: none; }
QFrame#bottombar { background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 rgba(30,27,20,0.92), stop:1 rgba(12,12,12,0.96)); border: 1px solid rgba(255,255,255,0.08); border-top: 1px solid rgba(212,175,55,0.22); border-radius: 14px; }
QFrame#sidebar { background: rgba(255,255,255,0.035); border: 1px solid rgba(255,255,255,0.08); border-radius: 14px; }
QFrame#mainstage { background: rgba(16,16,16,0.72); border: 1px solid rgba(255,255,255,0.06); border-radius: 14px; }
QFrame#card, QFrame#glasspill { background: rgba(23,23,23,0.78); border: 1px solid rgba(255,255,255,0.08); border-radius: 12px; }
QFrame#hero { background: qlineargradient(x1:0,y1:0,x2:1,y2:1, stop:0 #1d1709, stop:0.55 #141109, stop:1 #0a0a0a); border: 1px solid rgba(212,175,55,0.28); border-radius: 14px; }
QFrame#hero QLabel, QFrame#hero QLineEdit { background: transparent; }
QFrame#hero QLineEdit { background: rgba(0, 0, 0, 0.45); border: 1px solid rgba(255,255,255,0.14); border-radius: 18px; padding: 9px 14px; color: #F2F0E8; }
QLabel { background: transparent; }
QLabel#headline { font-size: 24px; font-weight: 800; color: #F2F0E8; letter-spacing: 0.2px; }
QLabel#sub { font-size: 12px; color: #929292; }
QLabel#goldlabel { color: #D4AF37; font-weight: 700; }
QLabel#brand { font-size: 17px; font-weight: 900; color: #F2F0E8; letter-spacing: 1.2px; }
QLabel#hometitle { font-size: 18px; font-weight: 800; color: #F2F0E8; padding: 10px 2px 2px 2px; }
QListWidget#homerow::item { border-radius: 12px; padding: 8px; color: #E6E3D8; }
QListWidget#homerow::item:hover { background: rgba(212,175,55,0.10); }
QListWidget#homerow::item:selected { background: rgba(212,175,55,0.16); color: #F5D76E; }
QLabel#sectionhdr { font-size: 10px; font-weight: 800; color: #8C6A18; letter-spacing: 1.4px; padding-left: 6px; margin-top: 10px; }
QLabel#pill { background: rgba(212,175,55,0.10); border: 1px solid rgba(212,175,55,0.38); border-radius: 14px; padding: 5px 12px; color: #D4AF37; font-weight: 700; }
QLabel#pillwarn { background: #261e12; border: 1px solid #6b4f1d; border-radius: 14px; padding: 5px 12px; color: #F5D76E; font-weight: 600; }
QPushButton { border-radius: 16px; border: 1px solid rgba(255,255,255,0.10); background: rgba(32,32,32,0.85); color: #F2F0E8; padding: 8px 14px; font-weight: 600; }
QPushButton:hover { background: rgba(48,44,34,0.95); border-color: rgba(212,175,55,0.45); }
QPushButton:pressed { background: #2a2416; border-color: #D4AF37; padding-top: 9px; padding-bottom: 7px; }
QPushButton:checked { background: rgba(212,175,55,0.16); border-color: #D4AF37; color: #F5D76E; }
QPushButton:disabled { color: #5a5a5a; background: rgba(20,20,20,0.7); border-color: rgba(255,255,255,0.05); }
QPushButton:focus { outline: none; }
QPushButton[busy="true"] { color: #8C6A18; border-style: dashed; border-color: #8C6A18; }
QPushButton#primary { background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #F5D76E, stop:0.5 #D4AF37, stop:1 #B8932B); border: 1px solid #D4AF37; color: #0b0a08; font-weight: 800; }
QPushButton#primary:hover { background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #FBE59A, stop:1 #D4AF37); border-color: #F5D76E; }
QPushButton#primary:pressed { background: #B8932B; border-color: #8C6A18; }
QPushButton#primary:disabled { background: #3a3220; color: #7a6a40; border-color: #3a3220; }
QPushButton#chip { border-radius: 14px; border: 1px solid rgba(255,255,255,0.09); background: rgba(28,28,28,0.85); color: #E6E3D8; padding: 6px 13px; font-size: 12px; font-weight: 600; }
QPushButton#chip:hover { background: rgba(48,44,34,0.95); border-color: rgba(212,175,55,0.45); color: #F2F0E8; }
QPushButton#chip:pressed { background: #2a2416; }
QPushButton#chip:checked { background: #D4AF37; color: #0b0a08; border-color: #D4AF37; }
QPushButton#chip:disabled { color: #5a5a5a; border-color: rgba(255,255,255,0.04); }
QPushButton#side { text-align: left; border: none; border-radius: 10px; background: transparent; padding: 10px 12px; color: #929292; font-weight: 600; font-size: 13px; }
QPushButton#navcircle { border-radius: 16px; border: 1px solid rgba(255,255,255,0.08); background: rgba(32,32,32,0.85); color: #F2F0E8; min-width: 32px; max-width: 32px; min-height: 32px; max-height: 32px; padding: 0; font-size: 14px; font-weight: 700; }
QPushButton#navcircle:hover { background: rgba(48,44,34,0.95); border-color: rgba(212,175,55,0.5); }
QPushButton#navcircle:disabled { color: #4a4a4a; background: rgba(16,16,16,0.7); }
QFrame#navpill { background: rgba(32,32,32,0.85); border: 1px solid rgba(255,255,255,0.08); border-radius: 17px; min-height: 34px; max-height: 34px; }
QPushButton#navpill_btn { border: none; background: transparent; border-radius: 15px; min-width: 34px; max-width: 34px; min-height: 30px; max-height: 30px; padding: 0; }
QPushButton#navpill_btn:hover { background: rgba(212,175,55,0.14); }
QPushButton#navpill_btn:disabled { background: transparent; }
QLineEdit#omnibar { background: rgba(23,23,23,0.85); border: 1px solid rgba(255,255,255,0.09); border-radius: 18px; padding: 8px 16px; color: #F2F0E8; font-size: 13px; }
QLineEdit#omnibar:focus { border: 1px solid #D4AF37; background: rgba(32,30,24,0.95); }
QLabel#statvalue { color: #D4AF37; font-size: 20px; font-weight: 800; }
QLabel#statlabel { color: #929292; font-size: 11px; }
QScrollArea { border: none; background: transparent; }
QScrollArea > QWidget > QWidget { background: transparent; }
QScrollBar:vertical { background: transparent; width: 8px; margin: 4px 0; }
QScrollBar::handle:vertical { background: rgba(255,255,255,0.12); border-radius: 4px; min-height: 32px; }
QScrollBar::handle:vertical:hover { background: rgba(212,175,55,0.55); }
QScrollBar:horizontal { background: transparent; height: 8px; margin: 0 4px; }
QScrollBar::handle:horizontal { background: rgba(255,255,255,0.12); border-radius: 4px; min-width: 32px; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0px; height: 0px; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QListWidget { background: transparent; border: none; outline: none; }
QListWidget::item { border-radius: 8px; padding: 6px 8px; color: #D9D6CC; }
QListWidget::item:hover { background: rgba(255,255,255,0.05); }
QListWidget::item:selected { background: rgba(212,175,55,0.14); color: #F5D76E; font-weight: 700; }
QTableWidget::item { border-bottom: 1px solid rgba(255,255,255,0.05); padding: 4px 6px; }
QTableWidget::item:hover { background: rgba(255,255,255,0.035); }
QTableWidget::item:selected { background: rgba(212,175,55,0.14); color: #F5D76E; }
QComboBox QAbstractItemView { background: #171717; border: 1px solid rgba(212,175,55,0.3); selection-background-color: #D4AF37; selection-color: #0b0a08; outline: none; }
QLineEdit, QPlainTextEdit, QComboBox { background: rgba(23,23,23,0.85); border: 1px solid rgba(255,255,255,0.09); border-radius: 9px; padding: 8px 10px; selection-background-color: #D4AF37; selection-color: #0b0a08; color: #F2F0E8; }
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus { border: 1px solid rgba(212,175,55,0.7); }
QComboBox:hover { border-color: rgba(212,175,55,0.45); }
QComboBox::drop-down { border: none; width: 22px; }
QPlainTextEdit { font-family: 'Cascadia Mono', 'Consolas'; font-size: 11px; }
QTableWidget { background: transparent; alternate-background-color: rgba(255,255,255,0.018); border: none; gridline-color: transparent; outline: none; }
QHeaderView { background: transparent; }
QHeaderView::section { background: transparent; padding: 8px 6px; border: none; border-bottom: 1px solid rgba(212,175,55,0.18); font-weight: 700; color: #8C8A82; font-size: 11px; text-transform: uppercase; }
QTableCornerButton::section { background: transparent; border: none; }
QProgressBar { background: rgba(255,255,255,0.07); border: 0; border-radius: 3px; height: 4px; color: transparent; }
QProgressBar::chunk { background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #8C6A18, stop:1 #F5D76E); border-radius: 3px; }
QCheckBox, QRadioButton { spacing: 9px; background: transparent; color: #E6E3D8; }
QCheckBox::indicator { width: 16px; height: 16px; border-radius: 4px; border: 1px solid rgba(255,255,255,0.22); background: rgba(23,23,23,0.9); }
QCheckBox::indicator:hover { border-color: #D4AF37; }
QCheckBox::indicator:checked { background: #D4AF37; border-color: #D4AF37; }
QMenu { background: rgba(23,23,23,0.97); border: 1px solid rgba(212,175,55,0.25); border-radius: 10px; padding: 6px; }
QMenu::item { padding: 6px 18px; border-radius: 6px; color: #F2F0E8; }
QMenu::item:selected { background: rgba(212,175,55,0.18); color: #F5D76E; }
QToolTip { background: #171717; color: #F2F0E8; border: 1px solid rgba(212,175,55,0.35); padding: 6px 8px; border-radius: 6px; }
QMessageBox QLabel { color: #F2F0E8; }
QSlider::groove:horizontal { background: rgba(255,255,255,0.16); height: 4px; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #D4AF37; height: 4px; border-radius: 2px; }
QSlider::handle:horizontal { background: #F2F0E8; width: 12px; height: 12px; margin: -4px 0; border-radius: 6px; }
QSlider::handle:horizontal:hover { background: #F5D76E; }
QPushButton#player_icon { border: none; background: transparent; color: #a8a59c; padding: 4px 6px; border-radius: 8px; }
QPushButton#player_icon:hover { background: rgba(212,175,55,0.12); color: #F2F0E8; }
QPushButton#player_icon:checked { color: #D4AF37; background: rgba(212,175,55,0.10); }
QPushButton#player_play { border: 1px solid rgba(212,175,55,0.45); background: rgba(212,175,55,0.10); color: #F2F0E8; padding: 2px 6px; border-radius: 19px; }
QPushButton#player_play:hover { background: rgba(212,175,55,0.24); border-color: #D4AF37; }
QPushButton#player_play:pressed { background: rgba(212,175,55,0.35); }
QSlider#tidalseek { background: transparent; min-height: 16px; }
QSlider#tidalseek::groove:horizontal { background: rgba(255,255,255,0.16); height: 3px; border-radius: 1px; }
QSlider#tidalseek::sub-page:horizontal { background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #8C6A18, stop:1 #D4AF37); height: 3px; border-radius: 1px; }
QSlider#tidalseek::add-page:horizontal { background: rgba(255,255,255,0.16); height: 3px; border-radius: 1px; }
QSlider#tidalseek::handle:horizontal { background: #F2F0E8; width: 10px; height: 10px; margin: -4px 0; border-radius: 5px; }
QSlider#tidalseek::handle:horizontal:hover { background: #F5D76E; }
QPushButton#np_tab { border: none; background: transparent; color: rgba(242,240,232,0.72); font-size: 13px; font-weight: 700; padding: 6px 14px; border-radius: 16px; }
QPushButton#np_tab:hover { color: #F2F0E8; background: rgba(255,255,255,0.08); }
QPushButton#np_tab:checked { color: #F5D76E; background: rgba(212,175,55,0.14); border: 1.5px solid rgba(212,175,55,0.75); }
'''


class FlowLayout(QLayout):
    """Linha de botões que quebra para a linha de baixo quando falta largura (telas 1280/1366)."""

    def __init__(self, parent=None, spacing: int = 6):
        super().__init__(parent)
        self._items = []
        self._spacing = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def setSpacing(self, spacing: int):
        self._spacing = int(spacing)

    def spacing(self) -> int:
        return self._spacing

    def addStretch(self, *_a):
        pass

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, i):
        return self._items[i] if 0 <= i < len(self._items) else None

    def takeAt(self, i):
        return self._items.pop(i) if 0 <= i < len(self._items) else None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for it in self._items:
            size = size.expandedTo(it.minimumSize())
        m = self.contentsMargins()
        return size + QSize(m.left() + m.right(), m.top() + m.bottom())

    def _do_layout(self, rect, test_only):
        m = self.contentsMargins()
        eff = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x, y, line_h = eff.x(), eff.y(), 0
        for it in self._items:
            w = it.widget()
            if w is not None and w.isHidden():
                continue
            hint = it.sizeHint()
            next_x = x + hint.width() + self._spacing
            if next_x - self._spacing > eff.right() + 1 and line_h > 0:
                x = eff.x()
                y += line_h + self._spacing
                next_x = x + hint.width() + self._spacing
                line_h = 0
            if not test_only:
                it.setGeometry(QRect(QPointF(x, y).toPoint(), hint))
            x = next_x
            line_h = max(line_h, hint.height())
        return y + line_h - rect.y() + m.bottom()


def _set_busy(btn, busy: bool, busy_text: str = '') -> None:
    """Estado de carregamento padronizado para botões (texto + borda tracejada dourada + desabilitado)."""
    if btn is None:
        return
    if busy:
        if btn.property('idleText') is None:
            btn.setProperty('idleText', btn.text())
        if busy_text:
            btn.setText('⏳ ' + busy_text)
    elif btn.property('idleText') is not None:
        btn.setText(str(btn.property('idleText')))
        btn.setProperty('idleText', None)
    btn.setProperty('busy', 'true' if busy else 'false')
    btn.setEnabled(not busy)
    btn.style().unpolish(btn)
    btn.style().polish(btn)


LINE_ICON_KINDS = ('home', 'explore', 'radio', 'songs', 'artists', 'albums', 'favorites', 'downloads', 'history',
                   'settings', 'collapse', 'expand')


def _make_line_icon(kind: str, color: str = '#929292', size: int = 20) -> QPixmap:
    """Ícones de linha fina no estilo do Apple Music (desenhados em vetor, nítidos em qualquer escala)."""
    s2 = size * 2
    pix = QPixmap(s2, s2)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    pen = QPen(QColor(color), s2 * 0.075)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    u = s2 / 24.0
    P = lambda x, y: QPointF(x * u, y * u)
    R = lambda x, y, w, h: QRectF(x * u, y * u, w * u, h * u)
    if kind == 'home':
        path = QPainterPath(P(3.5, 11))
        path.lineTo(P(12, 3.8))
        path.lineTo(P(20.5, 11))
        p.drawPath(path)
        p.drawRoundedRect(R(6, 10, 12, 10.5), 1.6 * u, 1.6 * u)
        p.drawLine(P(10.5, 20.5), P(10.5, 15.5))
        p.drawLine(P(10.5, 15.5), P(13.5, 15.5))
        p.drawLine(P(13.5, 15.5), P(13.5, 20.5))
    elif kind == 'explore':
        for x, y in ((4, 4), (13.5, 4), (4, 13.5), (13.5, 13.5)):
            p.drawRoundedRect(R(x, y, 6.5, 6.5), 1.6 * u, 1.6 * u)
    elif kind == 'radio':
        p.drawEllipse(P(12, 12), 1.6 * u, 1.6 * u)
        p.drawArc(R(7.2, 7.2, 9.6, 9.6), 45 * 16, 90 * 16)
        p.drawArc(R(7.2, 7.2, 9.6, 9.6), 225 * 16, 90 * 16)
        p.drawArc(R(3.2, 3.2, 17.6, 17.6), 45 * 16, 90 * 16)
        p.drawArc(R(3.2, 3.2, 17.6, 17.6), 225 * 16, 90 * 16)
        p.drawArc(R(7.2, 7.2, 9.6, 9.6), -45 * 16, 90 * 16)
        p.drawArc(R(7.2, 7.2, 9.6, 9.6), 135 * 16, 90 * 16)
    elif kind == 'songs':
        p.drawLine(P(15, 4), P(15, 16.5))
        p.drawLine(P(15, 4), P(19.5, 6))
        p.drawEllipse(P(11.6, 17), 3.4 * u, 2.7 * u)
    elif kind == 'artists':
        p.drawRoundedRect(R(9, 3.5, 6, 10), 3 * u, 3 * u)
        p.drawArc(R(6.5, 7, 11, 10), 200 * 16, 140 * 16)
        p.drawLine(P(12, 17), P(12, 20.5))
        p.drawLine(P(9, 20.5), P(15, 20.5))
    elif kind == 'albums':
        p.drawRoundedRect(R(4.5, 7, 15, 13.5), 2 * u, 2 * u)
        p.drawLine(P(6.5, 4.5), P(17.5, 4.5))
        p.drawEllipse(P(12, 13.7), 2.2 * u, 2.2 * u)
    elif kind == 'favorites':
        path = QPainterPath(P(12, 20))
        path.cubicTo(P(4, 14.5), P(2.5, 9.5), P(5.2, 6.6))
        path.cubicTo(P(7.6, 4.1), P(10.8, 5), P(12, 7.6))
        path.cubicTo(P(13.2, 5), P(16.4, 4.1), P(18.8, 6.6))
        path.cubicTo(P(21.5, 9.5), P(20, 14.5), P(12, 20))
        p.drawPath(path)
    elif kind == 'downloads':
        p.drawLine(P(12, 3.8), P(12, 14.5))
        p.drawLine(P(7.5, 10.2), P(12, 14.8))
        p.drawLine(P(16.5, 10.2), P(12, 14.8))
        p.drawLine(P(4.5, 15.5), P(4.5, 19.5))
        p.drawLine(P(4.5, 19.5), P(19.5, 19.5))
        p.drawLine(P(19.5, 19.5), P(19.5, 15.5))
    elif kind == 'history':
        p.drawEllipse(P(12, 12), 8.3 * u, 8.3 * u)
        p.drawLine(P(12, 7), P(12, 12))
        p.drawLine(P(12, 12), P(15.4, 14))
    elif kind == 'settings':
        p.drawEllipse(P(12, 12), 3 * u, 3 * u)
        for i in range(8):
            import math as _m
            a = i * _m.pi / 4
            p.drawLine(P(12 + 6.2 * _m.cos(a), 12 + 6.2 * _m.sin(a)), P(12 + 8.6 * _m.cos(a), 12 + 8.6 * _m.sin(a)))
        p.drawEllipse(P(12, 12), 6.2 * u, 6.2 * u)
    elif kind in ('collapse', 'expand'):
        x_bar = 5 if kind == 'collapse' else 19
        p.drawLine(P(x_bar, 5), P(x_bar, 19))
        if kind == 'collapse':
            p.drawLine(P(19, 12), P(9, 12))
            p.drawLine(P(9, 12), P(13, 8))
            p.drawLine(P(9, 12), P(13, 16))
        else:
            p.drawLine(P(5, 12), P(15, 12))
            p.drawLine(P(15, 12), P(11, 8))
            p.drawLine(P(15, 12), P(11, 16))
    p.end()
    pix.setDevicePixelRatio(2.0)
    return pix


GENRE_PALETTES = {
    'Rock': ('#7a0f14', '#e0432f', '#f3c27a'), 'Indie': ('#0e4d55', '#3ba3a0', '#f0d48a'),
    'Hip-Hop': ('#2b0f4f', '#7a3fd0', '#e7b65c'), 'Funk & Phonk': ('#4a0838', '#d13b8f', '#ffd166'),
    'Eletrônica': ('#0a1f5c', '#2f6bff', '#7af0ff'), 'MPB & Brasil': ('#0b4d2c', '#2fa35b', '#f6d84c'),
    'Pop': ('#5c0b3d', '#ff4f9a', '#ffd0e4'), 'R&B & Soul': ('#4a1d08', '#d4702a', '#f7c98b'),
    'Anime & J-Pop': ('#2a0f5c', '#a05cff', '#ffc2e0'), 'K-Pop': ('#4a0b52', '#e05cd6', '#ffd6f2'),
    'Jazz': ('#3d2606', '#b67a1d', '#f5d38c'), 'Clássica': ('#2a2416', '#a69067', '#f2ebd8'),
    'Variados': ('#2a2310', '#8C6A18', '#F5D76E'),
}


def _palette_for(key: str) -> tuple[str, str, str]:
    for k, pal in GENRE_PALETTES.items():
        if k.lower() in (key or '').lower():
            return pal
    import hashlib as _h
    pals = list(GENRE_PALETTES.values())
    return pals[int(_h.md5((key or 'x').encode('utf-8')).hexdigest(), 16) % len(pals)]


def _mix_color(c1: QColor, c2: QColor, t: float) -> QColor:
    return QColor(int(c1.red() + (c2.red() - c1.red()) * t), int(c1.green() + (c2.green() - c1.green()) * t),
                  int(c1.blue() + (c2.blue() - c1.blue()) * t))


def _render_collection_cover(kicker: str, title: str, palette_key: str = '', photo: QPixmap | None = None,
                             size: int = 312) -> QPixmap:
    """Capa no estilo dos cards "Top 100" do Apple Music: título grande, marca no canto e mosaico de cores
    (ou a foto do artista, nas rádios), na identidade Black & Gold."""
    pix = QPixmap(size, size)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    card = QPainterPath()
    card.addRoundedRect(QRectF(0, 0, size, size), size * 0.035, size * 0.035)
    p.setClipPath(card)
    p.fillRect(0, 0, size, size, QColor('#141414'))
    pad = size * 0.055
    f = p.font()
    f.setFamily('Segoe UI')
    f.setBold(True)
    f.setPixelSize(int(size * 0.075))
    p.setFont(f)
    p.setPen(QColor('#D4AF37'))
    p.drawText(QRectF(pad, pad * 0.8, size * 0.62, size * 0.1), Qt.AlignLeft | Qt.AlignVCenter, kicker)
    f.setPixelSize(int(size * 0.048))
    p.setFont(f)
    p.setPen(QColor('#F2F0E8'))
    p.drawText(QRectF(size * 0.55, pad * 0.8, size * 0.4, size * 0.1), Qt.AlignRight | Qt.AlignVCenter, '◆ ZERO')
    f.setPixelSize(int(size * 0.105))
    p.setFont(f)
    fm = p.fontMetrics()
    title_txt = fm.elidedText(title, Qt.ElideRight, int(size - 2 * pad))
    p.drawText(QRectF(pad, size * 0.15, size - 2 * pad, size * 0.16), Qt.AlignLeft | Qt.AlignVCenter, title_txt)
    art = QRectF(pad, size * 0.335, size - 2 * pad, size * 0.61)
    if photo is not None and not photo.isNull():
        sc = photo.scaled(int(art.width()), int(art.height()), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        sx = (sc.width() - art.width()) / 2
        sy = (sc.height() - art.height()) / 2
        p.drawPixmap(art.toRect(), sc, QRectF(sx, sy, art.width(), art.height()).toRect())
        g = QLinearGradient(art.topLeft(), art.bottomLeft())
        g.setColorAt(0.55, QColor(0, 0, 0, 0))
        g.setColorAt(1.0, QColor(0, 0, 0, 120))
        p.fillRect(art, g)
    else:
        c0, c1, c2 = (QColor(c) for c in _palette_for(palette_key or title))
        cols, rows = 6, 4
        cw, ch = art.width() / cols, art.height() / rows
        for r in range(rows):
            for c in range(cols):
                t = (c / (cols - 1)) * 0.75 + (r / (rows - 1)) * 0.25
                base = _mix_color(c1, c2, t) if t < 0.7 else _mix_color(c2, c0, (t - 0.7) / 0.3)
                if (r + c) % 3 == 0:
                    base = _mix_color(base, c0, 0.35)
                p.fillRect(QRectF(art.x() + c * cw, art.y() + r * ch, cw + 0.6, ch + 0.6), base)
    p.end()
    return pix


def _make_brand_mark(size: int = 30) -> QPixmap:
    """Marca Zero Music: Z dourado sobre disco preto com aro dourado (vetorial, sem arquivo externo)."""
    pix = QPixmap(size * 2, size * 2)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    s2 = size * 2
    grad = QRadialGradient(QPointF(s2 * 0.35, s2 * 0.3), s2 * 0.75)
    grad.setColorAt(0.0, QColor('#1d1709'))
    grad.setColorAt(1.0, QColor('#050505'))
    p.setBrush(grad)
    p.setPen(QPen(QColor(212, 175, 55, 200), s2 * 0.045))
    p.drawEllipse(QRectF(s2 * 0.04, s2 * 0.04, s2 * 0.92, s2 * 0.92))
    gold = QLinearGradient(QPointF(0, s2 * 0.28), QPointF(0, s2 * 0.72))
    gold.setColorAt(0.0, QColor('#F5D76E'))
    gold.setColorAt(1.0, QColor('#B8932B'))
    z = QPolygonF([QPointF(s2 * x, s2 * y) for x, y in (
        (0.30, 0.29), (0.70, 0.29), (0.70, 0.37), (0.43, 0.63), (0.70, 0.63),
        (0.70, 0.71), (0.30, 0.71), (0.30, 0.63), (0.57, 0.37), (0.30, 0.37))])
    p.setPen(Qt.NoPen)
    p.setBrush(gold)
    p.drawPolygon(z)
    p.end()
    pix.setDevicePixelRatio(2.0)
    return pix


def _make_player_icon(kind: str, color: str = '#ffffff', size: int = 20) -> QIcon:
    """Draw razor-sharp white TIDAL-style monochrome vector icons for player controls."""
    pix = QPixmap(size, size)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    col = QColor(color)
    s = float(size)

    if kind == 'play':
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        tri = QPolygonF([QPointF(s * 0.28, s * 0.16), QPointF(s * 0.84, s * 0.50), QPointF(s * 0.28, s * 0.84)])
        p.drawPolygon(tri)
    elif kind == 'pause':
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        bw = max(2.2, s * 0.17)
        p.drawRoundedRect(int(s * 0.25), int(s * 0.18), int(bw), int(s * 0.64), 1, 1)
        p.drawRoundedRect(int(s * 0.58), int(s * 0.18), int(bw), int(s * 0.64), 1, 1)
    elif kind == 'prev':
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        p.drawRect(int(s * 0.20), int(s * 0.22), max(2, int(s * 0.11)), int(s * 0.56))
        tri = QPolygonF([QPointF(s * 0.80, s * 0.20), QPointF(s * 0.34, s * 0.50), QPointF(s * 0.80, s * 0.80)])
        p.drawPolygon(tri)
    elif kind == 'next':
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        tri = QPolygonF([QPointF(s * 0.20, s * 0.20), QPointF(s * 0.66, s * 0.50), QPointF(s * 0.20, s * 0.80)])
        p.drawPolygon(tri)
        p.drawRect(int(s * 0.69), int(s * 0.22), max(2, int(s * 0.11)), int(s * 0.56))
    elif kind == 'shuffle':
        pen = QPen(col, max(1.6, s * 0.09), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        p1 = QPainterPath()
        p1.moveTo(s * 0.16, s * 0.30)
        p1.cubicTo(s * 0.44, s * 0.30, s * 0.52, s * 0.70, s * 0.82, s * 0.70)
        p.drawPath(p1)
        p2 = QPainterPath()
        p2.moveTo(s * 0.16, s * 0.70)
        p2.cubicTo(s * 0.44, s * 0.70, s * 0.52, s * 0.30, s * 0.82, s * 0.30)
        p.drawPath(p2)
        p.drawLine(QPointF(s * 0.72, s * 0.20), QPointF(s * 0.84, s * 0.30))
        p.drawLine(QPointF(s * 0.72, s * 0.40), QPointF(s * 0.84, s * 0.30))
        p.drawLine(QPointF(s * 0.72, s * 0.60), QPointF(s * 0.84, s * 0.70))
        p.drawLine(QPointF(s * 0.72, s * 0.80), QPointF(s * 0.84, s * 0.70))
    elif kind == 'repeat':
        pen = QPen(col, max(1.6, s * 0.09), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        p1 = QPainterPath()
        p1.moveTo(s * 0.18, s * 0.46)
        p1.lineTo(s * 0.18, s * 0.30)
        p1.lineTo(s * 0.80, s * 0.30)
        p.drawPath(p1)
        p.drawLine(QPointF(s * 0.70, s * 0.20), QPointF(s * 0.82, s * 0.30))
        p.drawLine(QPointF(s * 0.70, s * 0.40), QPointF(s * 0.82, s * 0.30))
        p2 = QPainterPath()
        p2.moveTo(s * 0.82, s * 0.54)
        p2.lineTo(s * 0.82, s * 0.70)
        p2.lineTo(s * 0.20, s * 0.70)
        p.drawPath(p2)
        p.drawLine(QPointF(s * 0.30, s * 0.60), QPointF(s * 0.18, s * 0.70))
        p.drawLine(QPointF(s * 0.30, s * 0.80), QPointF(s * 0.18, s * 0.70))
    elif kind == 'chevron_left':
        pen = QPen(col, max(2.0, s * 0.115), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        path = QPainterPath()
        path.moveTo(s * 0.64, s * 0.22)
        path.lineTo(s * 0.34, s * 0.50)
        path.lineTo(s * 0.64, s * 0.78)
        p.drawPath(path)
    elif kind == 'chevron_right':
        pen = QPen(col, max(2.0, s * 0.115), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        path = QPainterPath()
        path.moveTo(s * 0.36, s * 0.22)
        path.lineTo(s * 0.66, s * 0.50)
        path.lineTo(s * 0.36, s * 0.78)
        p.drawPath(path)
    elif kind == 'home':
        pen = QPen(col, max(1.7, s * 0.09), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        path = QPainterPath()
        path.moveTo(s * 0.16, s * 0.48)
        path.lineTo(s * 0.50, s * 0.18)
        path.lineTo(s * 0.84, s * 0.48)
        path.moveTo(s * 0.26, s * 0.44)
        path.lineTo(s * 0.26, s * 0.82)
        path.lineTo(s * 0.74, s * 0.82)
        path.lineTo(s * 0.74, s * 0.44)
        p.drawPath(path)
    elif kind == 'settings':
        pen = QPen(col, max(1.7, s * 0.09), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        for y_f, cx_f in ((0.28, 0.38), (0.50, 0.64), (0.72, 0.42)):
            p.drawLine(QPointF(s * 0.18, s * y_f), QPointF(s * 0.82, s * y_f))
            p.setBrush(QColor('#15151a'))
            p.drawEllipse(QPointF(s * cx_f, s * y_f), s * 0.09, s * 0.09)
    elif kind == 'lyrics':
        pen = QPen(col, max(1.8, s * 0.09), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        p.drawLine(QPointF(s * 0.20, s * 0.28), QPointF(s * 0.80, s * 0.28))
        p.drawLine(QPointF(s * 0.20, s * 0.50), QPointF(s * 0.68, s * 0.50))
        p.drawLine(QPointF(s * 0.20, s * 0.72), QPointF(s * 0.54, s * 0.72))
    elif kind == 'fullscreen':
        pen = QPen(col, max(1.7, s * 0.09), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        for dx, dy in ((0.20, 0.20), (0.80, 0.20), (0.20, 0.80), (0.80, 0.80)):
            sx = 0.16 if dx < 0.5 else -0.16
            sy = 0.16 if dy < 0.5 else -0.16
            p.drawLine(QPointF(s * dx, s * dy), QPointF(s * (dx + sx), s * dy))
            p.drawLine(QPointF(s * dx, s * dy), QPointF(s * dx, s * (dy + sy)))
    elif kind in ('heart', 'heart_filled'):
        path = QPainterPath()
        path.moveTo(s * 0.50, s * 0.78)
        path.cubicTo(s * 0.04, s * 0.50, s * 0.22, s * 0.16, s * 0.50, s * 0.36)
        path.cubicTo(s * 0.78, s * 0.16, s * 0.96, s * 0.50, s * 0.50, s * 0.78)
        if kind == 'heart_filled':
            p.setPen(Qt.NoPen)
            p.setBrush(col)
            p.drawPath(path)
        else:
            p.setPen(QPen(col, max(1.7, s * 0.09), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPath(path)
    elif kind == 'sliders':
        pen = QPen(col, max(1.8, s * 0.10), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        for x_f, knob_f in ((0.26, 0.64), (0.50, 0.34), (0.74, 0.58)):
            p.drawLine(QPointF(s * x_f, s * 0.18), QPointF(s * x_f, s * 0.82))
            p.setBrush(col)
            p.drawEllipse(QPointF(s * x_f, s * knob_f), s * 0.085, s * 0.085)
            p.setBrush(Qt.NoBrush)
    elif kind == 'moon':
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        full = QPainterPath()
        full.addEllipse(QPointF(s * 0.50, s * 0.50), s * 0.34, s * 0.34)
        cut = QPainterPath()
        cut.addEllipse(QPointF(s * 0.64, s * 0.40), s * 0.32, s * 0.32)
        p.drawPath(full.subtracted(cut))
    elif kind == 'mini':
        pen = QPen(col, max(1.7, s * 0.085), Qt.SolidLine, Qt.SquareCap, Qt.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(s * 0.16, s * 0.22, s * 0.68, s * 0.56), s * 0.06, s * 0.06)
        p.setBrush(col)
        p.drawRoundedRect(QRectF(s * 0.46, s * 0.46, s * 0.30, s * 0.24), s * 0.04, s * 0.04)
    elif kind == 'queue':
        pen = QPen(col, max(1.8, s * 0.09), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        for y_f in (0.30, 0.50):
            p.drawLine(QPointF(s * 0.18, s * y_f), QPointF(s * 0.82, s * y_f))
        p.drawLine(QPointF(s * 0.18, s * 0.70), QPointF(s * 0.56, s * 0.70))
        p.setBrush(col)
        p.setPen(Qt.NoPen)
        tri = QPolygonF([QPointF(s * 0.66, s * 0.62), QPointF(s * 0.84, s * 0.72), QPointF(s * 0.66, s * 0.82)])
        p.drawPolygon(tri)
    elif kind in ('volume', 'volume_mute'):
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        spk = QPolygonF([
            QPointF(s * 0.14, s * 0.38), QPointF(s * 0.30, s * 0.38), QPointF(s * 0.46, s * 0.22),
            QPointF(s * 0.46, s * 0.78), QPointF(s * 0.30, s * 0.62), QPointF(s * 0.14, s * 0.62),
        ])
        p.drawPolygon(spk)
        pen = QPen(col, max(1.6, s * 0.075), Qt.SolidLine, Qt.RoundCap)
        p.setPen(pen)
        if kind == 'volume_mute':
            p.drawLine(QPointF(s * 0.60, s * 0.38), QPointF(s * 0.84, s * 0.62))
            p.drawLine(QPointF(s * 0.84, s * 0.38), QPointF(s * 0.60, s * 0.62))
        else:
            p.setBrush(Qt.NoBrush)
            p.drawArc(QRectF(s * 0.40, s * 0.28, s * 0.36, s * 0.44), -55 * 16, 110 * 16)
            p.drawArc(QRectF(s * 0.44, s * 0.18, s * 0.50, s * 0.64), -50 * 16, 100 * 16)
    else:
        _draw_ui_icon(p, kind, col, s)
    p.end()
    return QIcon(pix)


def _draw_ui_icon(p: QPainter, kind: str, col: QColor, s: float) -> None:
    """Line icons for general UI actions (download, refresh, folder...), same stroke as the player."""
    w = max(1.5, s * 0.085)
    pen = QPen(col, w, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    P = lambda x, y: QPointF(s * x, s * y)  # noqa: E731

    def poly(pts, fill=False, closed=True):
        pg = QPolygonF([P(x, y) for x, y in pts])
        if fill:
            p.setPen(Qt.NoPen)
            p.setBrush(col)
            p.drawPolygon(pg)
            p.setBrush(Qt.NoBrush)
            p.setPen(pen)
        elif closed:
            p.drawPolygon(pg)
        else:
            p.drawPolyline(pg)

    if kind == 'download':
        p.drawLine(P(0.5, 0.14), P(0.5, 0.62))
        poly([(0.30, 0.44), (0.5, 0.64), (0.70, 0.44)], closed=False)
        p.drawLine(P(0.20, 0.82), P(0.80, 0.82))
    elif kind == 'upload':
        p.drawLine(P(0.5, 0.66), P(0.5, 0.18))
        poly([(0.30, 0.36), (0.5, 0.16), (0.70, 0.36)], closed=False)
        p.drawLine(P(0.20, 0.82), P(0.80, 0.82))
    elif kind == 'refresh':
        p.drawArc(QRectF(s * 0.20, s * 0.20, s * 0.60, s * 0.60), 50 * 16, 280 * 16)
        poly([(0.60, 0.16), (0.80, 0.24), (0.66, 0.40)], fill=True)
    elif kind == 'close':
        p.drawLine(P(0.26, 0.26), P(0.74, 0.74))
        p.drawLine(P(0.74, 0.26), P(0.26, 0.74))
    elif kind == 'stop':
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        p.drawRoundedRect(QRectF(s * 0.24, s * 0.24, s * 0.52, s * 0.52), s * 0.06, s * 0.06)
    elif kind == 'check':
        poly([(0.20, 0.52), (0.42, 0.72), (0.80, 0.30)], closed=False)
    elif kind == 'checkbox':
        p.drawRoundedRect(QRectF(s * 0.16, s * 0.16, s * 0.68, s * 0.68), s * 0.12, s * 0.12)
        poly([(0.30, 0.50), (0.45, 0.64), (0.70, 0.36)], closed=False)
    elif kind == 'sparkle':
        poly([(0.5, 0.10), (0.59, 0.41), (0.90, 0.5), (0.59, 0.59), (0.5, 0.90),
              (0.41, 0.59), (0.10, 0.5), (0.41, 0.41)], fill=True)
    elif kind == 'folder':
        poly([(0.12, 0.26), (0.40, 0.26), (0.48, 0.34), (0.88, 0.34), (0.88, 0.80), (0.12, 0.80)])
    elif kind == 'key':
        p.drawEllipse(QRectF(s * 0.14, s * 0.34, s * 0.32, s * 0.32))
        p.drawLine(P(0.46, 0.50), P(0.88, 0.50))
        p.drawLine(P(0.74, 0.50), P(0.74, 0.66))
        p.drawLine(P(0.86, 0.50), P(0.86, 0.62))
    elif kind == 'search':
        p.drawEllipse(QRectF(s * 0.18, s * 0.18, s * 0.48, s * 0.48))
        p.drawLine(P(0.60, 0.60), P(0.84, 0.84))
    elif kind == 'trash':
        p.drawLine(P(0.18, 0.28), P(0.82, 0.28))
        poly([(0.40, 0.28), (0.40, 0.18), (0.60, 0.18), (0.60, 0.28)], closed=False)
        poly([(0.28, 0.32), (0.72, 0.32), (0.68, 0.84), (0.32, 0.84)])
    elif kind == 'send':
        p.drawRoundedRect(QRectF(s * 0.30, s * 0.10, s * 0.40, s * 0.80), s * 0.08, s * 0.08)
        p.drawLine(P(0.46, 0.78), P(0.54, 0.78))
    elif kind == 'list':
        p.drawRoundedRect(QRectF(s * 0.22, s * 0.16, s * 0.56, s * 0.70), s * 0.08, s * 0.08)
        for y in (0.38, 0.52, 0.66):
            p.drawLine(P(0.34, y), P(0.66, y))
    elif kind == 'tag':
        poly([(0.14, 0.14), (0.52, 0.14), (0.86, 0.48), (0.48, 0.86), (0.14, 0.52)])
        p.setBrush(col)
        p.drawEllipse(QPointF(s * 0.33, s * 0.33), s * 0.05, s * 0.05)
        p.setBrush(Qt.NoBrush)
    elif kind == 'spectrum':
        for x, h in ((0.20, 0.30), (0.36, 0.56), (0.52, 0.70), (0.68, 0.44), (0.84, 0.20)):
            p.drawLine(P(x, 0.84), P(x, 0.84 - h))
    elif kind == 'health':
        p.drawEllipse(QRectF(s * 0.14, s * 0.14, s * 0.72, s * 0.72))
        poly([(0.32, 0.52), (0.45, 0.65), (0.69, 0.38)], closed=False)
    elif kind == 'watch':
        p.drawRoundedRect(QRectF(s * 0.26, s * 0.26, s * 0.48, s * 0.48), s * 0.12, s * 0.12)
        p.drawLine(P(0.38, 0.26), P(0.40, 0.10))
        p.drawLine(P(0.62, 0.26), P(0.60, 0.10))
        p.drawLine(P(0.38, 0.74), P(0.40, 0.90))
        p.drawLine(P(0.62, 0.74), P(0.60, 0.90))
        poly([(0.50, 0.38), (0.50, 0.50), (0.60, 0.56)], closed=False)
    elif kind == 'bolt':
        poly([(0.58, 0.08), (0.24, 0.56), (0.48, 0.56), (0.42, 0.92), (0.78, 0.42), (0.54, 0.42), (0.60, 0.08)], fill=True)
    elif kind == 'gem':
        poly([(0.20, 0.38), (0.34, 0.18), (0.66, 0.18), (0.80, 0.38), (0.50, 0.86)])
        p.drawLine(P(0.20, 0.38), P(0.80, 0.38))
        poly([(0.40, 0.18), (0.50, 0.38), (0.60, 0.18)], closed=False)
    elif kind == 'headphones':
        p.drawArc(QRectF(s * 0.18, s * 0.16, s * 0.64, s * 0.64), 0, 180 * 16)
        p.setBrush(col)
        p.drawRoundedRect(QRectF(s * 0.14, s * 0.50, s * 0.16, s * 0.30), s * 0.05, s * 0.05)
        p.drawRoundedRect(QRectF(s * 0.70, s * 0.50, s * 0.16, s * 0.30), s * 0.05, s * 0.05)
        p.setBrush(Qt.NoBrush)
    elif kind == 'hourglass':
        p.drawLine(P(0.26, 0.14), P(0.74, 0.14))
        p.drawLine(P(0.26, 0.86), P(0.74, 0.86))
        poly([(0.32, 0.14), (0.68, 0.86)], closed=False)
        poly([(0.68, 0.14), (0.32, 0.86)], closed=False)


# Leading symbols/emoji used in button labels -> vector icon kind (item 15 do redesign).
_SYMBOL_ICON = {
    '⬇': 'download', '▶': 'play', '⏸': 'pause', '⏹': 'stop', '✕': 'close', '✖': 'close',
    '✨': 'sparkle', '↻': 'refresh', '🔄': 'refresh', '📁': 'folder', '📂': 'folder', '🔑': 'key',
    '🔍': 'search', '🗑': 'trash', '☑': 'checkbox', '✓': 'check', '📲': 'send', '📱': 'send',
    '📤': 'upload', '📋': 'list', '🏷': 'tag', '🔬': 'spectrum', '🧹': 'health', '⌚': 'watch',
    '⚡': 'bolt', '💎': 'gem', '🏠': 'home', '🔀': 'shuffle', '🎚': 'sliders', '🎛': 'sliders',
    '⛶': 'fullscreen', '☾': 'moon', '⏳': 'hourglass', '♡': 'heart', '♥': 'heart_filled',
    '🎧': 'headphones',
}


def split_leading_symbol(text: str) -> tuple[str | None, str]:
    """Return (icon_kind, remaining_text) when ``text`` starts with a mapped symbol."""
    if not text:
        return None, text
    kind = _SYMBOL_ICON.get(text[0])
    if kind is None:
        return None, text
    rest = text[1:].lstrip('️').strip()
    return kind, rest


class _VecLabelMixin:
    """Renders a leading symbol/emoji of a button-like label as a crisp vector icon.

    The icon follows the widget's own text colour from the polished palette (so it matches
    the QSS: white on dark buttons, dark on gold ones) and is re-rendered on style, palette,
    font or DPI changes. QIcon derives the disabled look. Labels without a mapped symbol
    behave exactly like the plain Qt widget.
    """

    _vec_palette_role = QPalette.ButtonText

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._vec_kind = None
        self._vec_owned = False
        self._apply_label(super().text())

    def setText(self, text: str) -> None:  # noqa: N802 - Qt API
        self._apply_label(text)

    def _apply_label(self, text: str) -> None:
        kind, rest = split_leading_symbol(text or '')
        self._vec_kind = kind
        super().setText(rest if kind else (text or ''))
        self._render_vec_icon()

    def _render_vec_icon(self) -> None:
        if not self._vec_kind:
            if self._vec_owned:
                self.setIcon(QIcon())
                self._vec_owned = False
            return
        col = self.palette().color(self._vec_palette_role)
        icon_only = not super().text()
        side = int(round(self.fontMetrics().height() * (1.05 if icon_only else 0.9)))
        side = max(12, min(32, side))
        dpr = max(1.0, float(self.devicePixelRatioF()))
        self.setIcon(_make_player_icon(self._vec_kind, col.name(), int(round(side * max(2.0, dpr)))))
        self.setIconSize(QSize(side, side))
        self._vec_owned = True

    def event(self, e):
        res = super().event(e)
        if getattr(self, '_vec_kind', None) and e.type() in (
            QEvent.Polish, QEvent.StyleChange, QEvent.PaletteChange, QEvent.FontChange,
        ):
            self._render_vec_icon()
        return res


class ZButton(_VecLabelMixin, QPushButton):
    """QPushButton whose leading symbol/emoji becomes a vector icon (see _VecLabelMixin)."""


class ZCheckBox(_VecLabelMixin, QCheckBox):
    _vec_palette_role = QPalette.WindowText


class ZRadioButton(_VecLabelMixin, QRadioButton):
    _vec_palette_role = QPalette.WindowText


class ZComboBox(QComboBox):
    """QComboBox whose item labels starting with a symbol/emoji get a vector icon instead."""

    _ICON_COLOR = C_GOLD

    def _vec_item(self, text):
        kind, rest = split_leading_symbol(text or '')
        if not kind:
            return None, text
        return _make_player_icon(kind, self._ICON_COLOR, 36), rest

    def addItem(self, *args, **kwargs):  # noqa: N802 - Qt API
        if args and isinstance(args[0], str):
            icon, text = self._vec_item(args[0])
            if icon is not None:
                return super().addItem(icon, text, *args[1:], **kwargs)
        return super().addItem(*args, **kwargs)

    def addItems(self, texts):  # noqa: N802 - Qt API
        for t in texts:
            self.addItem(t)

    def insertItem(self, index, *args, **kwargs):  # noqa: N802 - Qt API
        if args and isinstance(args[0], str):
            icon, text = self._vec_item(args[0])
            if icon is not None:
                return super().insertItem(index, icon, text, *args[1:], **kwargs)
        return super().insertItem(index, *args, **kwargs)

    def setItemText(self, index, text):  # noqa: N802 - Qt API
        icon, clean = self._vec_item(text)
        if icon is not None:
            self.setItemIcon(index, icon)
        super().setItemText(index, clean)


_RE_LRC_LINE = re.compile(r'\[(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\]')


def parse_lrc_lyrics(raw: str) -> list[tuple[int, str]]:
    """Parse LRC timestamped lyrics or plain lyrics into [(time_ms, line_text)] without visible tags."""
    if not raw or not raw.strip():
        return []
    synced: list[tuple[int, str]] = []
    unsynced: list[tuple[int, str]] = []
    for raw_line in raw.splitlines():
        tags = list(_RE_LRC_LINE.finditer(raw_line))
        clean = _RE_LRC_LINE.sub('', raw_line).strip()
        if not clean:
            continue
        if tags:
            for m in tags:
                mins = int(m.group(1))
                secs = int(m.group(2))
                frac = m.group(3) or '0'
                ms = int(frac) * 10 if len(frac) == 2 else (int(frac) * 100 if len(frac) == 1 else int(frac))
                synced.append(((mins * 60 + secs) * 1000 + ms, clean))
        else:
            # Skip metadata tags like [ti:...], [ar:...]
            if re.match(r'^\[[a-zA-Z]{2,4}:.*\]$', raw_line.strip()):
                continue
            unsynced.append((-1, clean))
    if synced:
        synced.sort(key=lambda pair: pair[0])
        return synced
    return unsynced


class _LyricLineLabel(QLabel):
    clicked = Signal()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class SyncedLyricsView(QScrollArea):
    """Letras sincronizadas Black & Gold, com o motor portado do YumaPlayer (lyrics_engine).

    - linha ativa em dourado e centralizada, próximas em branco suave, já cantadas em cinza;
    - relógio suave entre as atualizações do player (LyricsClock), sem saltos ao pausar/retomar;
    - ajuste manual de sincronização (offset) e tag [offset:] do arquivo;
    - rolagem manual do usuário pausa o autoscroll por alguns segundos;
    - clique numa linha leva a música até ela.
    """
    seekRequested = Signal(int)
    offsetChanged = Signal(int)

    _STYLE_PAST = 'font-size: 24px; font-weight: 700; color: rgba(146,146,146,0.55); background: transparent; padding: 2px 0;'
    _STYLE_NEXT = 'font-size: 24px; font-weight: 700; color: rgba(242,240,232,0.78); background: transparent; padding: 2px 0;'
    _STYLE_FAR = 'font-size: 24px; font-weight: 700; color: rgba(242,240,232,0.42); background: transparent; padding: 2px 0;'
    _STYLE_ACTIVE = 'font-size: 29px; font-weight: 900; color: #D4AF37; background: transparent; padding: 4px 0;'
    _STYLE_PLAIN = 'font-size: 21px; font-weight: 600; color: rgba(242,240,232,0.86); background: transparent; padding: 2px 0;'
    USER_SCROLL_RESUME_MS = 6000

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setStyleSheet(
            'QScrollArea { background: transparent; border: none; }'
            'QScrollBar:vertical { background: transparent; width: 4px; margin: 12px 0; }'
            'QScrollBar::handle:vertical { background: rgba(212,175,55,0.35); border-radius: 2px; min-height: 28px; }'
            'QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }'
        )
        self._container = QWidget()
        self._container.setStyleSheet('background: transparent;')
        self._vbox = QVBoxLayout(self._container)
        self._vbox.setContentsMargins(12, 32, 24, 100)
        self._vbox.setSpacing(16)
        self.setWidget(self._container)
        self._lyrics = None
        self._lines: list[tuple[int, str]] = []
        self._times: list[int] = []
        self._labels: list[_LyricLineLabel] = []
        self._active_idx: int = -1
        self._user_offset_ms = 0
        self._file_offset_ms = 0
        self._user_scroll_until = 0.0
        self._romaji: list[str] = []
        self._transl: list[str] = []
        self.show_romaji = False
        self.show_transl = False
        self._clock = LyricsClock()
        self._scroll_anim = QPropertyAnimation(self.verticalScrollBar(), b'value', self)
        self._scroll_anim.setDuration(420)
        self._scroll_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._tick = QTimer(self)
        self._tick.setInterval(33)
        self._tick.timeout.connect(self._on_tick)

    # --- API -----------------------------------------------------------------
    @property
    def user_offset_ms(self) -> int:
        return self._user_offset_ms

    def set_user_offset(self, offset_ms: int):
        self._user_offset_ms = int(offset_ms)
        self._refresh_active(self._clock.position(), force=True)
        self.offsetChanged.emit(self._user_offset_ms)

    def line_texts(self) -> list[str]:
        return [t for _ts, t in self._lines]

    def set_extras(self, romaji: list[str] | None = None, transl: list[str] | None = None):
        if romaji is not None:
            self._romaji = list(romaji)
        if transl is not None:
            self._transl = list(transl)
        self._rerender_all()

    def set_show(self, romaji: bool | None = None, transl: bool | None = None):
        if romaji is not None:
            self.show_romaji = bool(romaji)
        if transl is not None:
            self.show_transl = bool(transl)
        self._rerender_all()

    def _line_html(self, i: int, pos_ms: int | None = None) -> str:
        import html as _html
        _ts, txt = self._lines[i]
        line = self._lyrics.lines[i] if self._lyrics and i < len(self._lyrics.lines) else None
        if pos_ms is not None and line is not None and line.words:
            eff = pos_ms + self._user_offset_ms + self._file_offset_ms
            parts = []
            for w in line.words:
                col = '#D4AF37' if w.start_ms <= eff else 'rgba(242,240,232,0.55)'
                parts.append(f'<span style="color:{col}">{_html.escape(w.text, quote=False)}</span>')
            body = ''.join(parts)
        else:
            body = _html.escape(txt, quote=False)
        extra = []
        if self.show_romaji and i < len(self._romaji) and self._romaji[i]:
            extra.append(f'<div style="font-size:15px; font-weight:600; color:rgba(200,198,190,0.80)">{_html.escape(self._romaji[i])}</div>')
        if self.show_transl and i < len(self._transl) and self._transl[i]:
            extra.append(f'<div style="font-size:15px; font-weight:600; color:rgba(212,175,55,0.80)">{_html.escape(self._transl[i])}</div>')
        return f'<div>{body}</div>' + ''.join(extra)

    def _rerender_all(self):
        for i, lbl in enumerate(self._labels):
            lbl.setText(self._line_html(i))
        self._refresh_active(self._clock.position(), force=True)

    def nudge_offset(self, delta_ms: int):
        self.set_user_offset(self._user_offset_ms + int(delta_ms))

    def is_synced(self) -> bool:
        return bool(self._lyrics and self._lyrics.synced)

    def set_playing(self, playing: bool, pos_ms: int | None = None):
        self._clock.set_playing(playing, pos_ms)
        if playing and self.is_synced() and self.isVisible():
            self._tick.start()
        else:
            self._tick.stop()
            self._refresh_active(self._clock.position())

    def set_lyrics(self, raw_text: str, user_offset_ms: int = 0):
        self._scroll_anim.stop()
        while self._vbox.count():
            item = self._vbox.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()  # some na hora: deleteLater só remove no próximo ciclo e deixaria "fantasmas"
                w.deleteLater()
        self._labels.clear()
        self._active_idx = -1
        self._user_offset_ms = int(user_offset_ms)
        self._lyrics = parse_lyrics(raw_text)
        self._file_offset_ms = self._lyrics.offset_ms
        self._lines = [(ln.time_ms, ln.text) for ln in self._lyrics.lines]
        self._times = [t for t, _ in self._lines]
        self._romaji = []
        self._transl = []
        if not self._lines:
            lbl = QLabel(raw_text.strip() if raw_text and len(raw_text.strip()) < 80 else 'Letra não disponível para esta faixa.')
            lbl.setStyleSheet('font-size: 20px; font-weight: 700; color: rgba(146,146,146,0.85); background: transparent;')
            lbl.setWordWrap(True)
            self._vbox.addWidget(lbl)
            self._vbox.addStretch()
            self._tick.stop()
            return
        synced = self._lyrics.synced
        for ts_ms, txt in self._lines:
            import html as _html
            lbl = _LyricLineLabel(_html.escape(txt, quote=False))
            lbl.setTextFormat(Qt.RichText)
            lbl.setWordWrap(True)
            lbl.setCursor(Qt.PointingHandCursor if ts_ms >= 0 else Qt.ArrowCursor)
            lbl.setStyleSheet(self._STYLE_FAR if synced else self._STYLE_PLAIN)
            if ts_ms >= 0:
                lbl.clicked.connect(lambda t=ts_ms: self._on_line_clicked(t))
            self._vbox.addWidget(lbl)
            self._labels.append(lbl)
        if synced:
            self._vbox.addSpacing(max(120, self.viewport().height() // 2))
        self._vbox.addStretch()
        self.verticalScrollBar().setValue(0)
        if synced and self._clock.playing and self.isVisible():
            self._tick.start()

    def update_position(self, pos_ms: int):
        """Posição real do player (chamado a cada positionChanged)."""
        smoothed = self._clock.update(pos_ms)
        self._refresh_active(smoothed)

    # --- interno ---------------------------------------------------------------
    def _on_line_clicked(self, ts_ms: int):
        self._user_scroll_until = 0.0
        target = max(0, ts_ms - self._user_offset_ms - self._file_offset_ms)
        self._clock.reset(target)
        self.seekRequested.emit(target)

    def _on_tick(self):
        if not self.isVisible():
            self._tick.stop()
            return
        self._refresh_active(self._clock.position())

    def wheelEvent(self, event):
        self._user_scroll_until = time.monotonic() + self.USER_SCROLL_RESUME_MS / 1000
        self._scroll_anim.stop()
        super().wheelEvent(event)

    def hideEvent(self, event):
        self._tick.stop()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if self._clock.playing and self.is_synced():
            self._tick.start()

    def _refresh_active(self, pos_ms: int, force: bool = False):
        if not self._lines or not self._labels or self._times[0] < 0:
            return
        new_idx = active_index(self._times, pos_ms, self._user_offset_ms, self._file_offset_ms)
        if 0 <= new_idx < len(self._labels) and self._lyrics and new_idx < len(self._lyrics.lines) \
                and self._lyrics.lines[new_idx].words:
            self._labels[new_idx].setText(self._line_html(new_idx, pos_ms))  # varredura palavra a palavra
        if new_idx == self._active_idx and not force:
            return
        old_idx = self._active_idx
        if 0 <= old_idx < len(self._labels) and old_idx != new_idx and self._lyrics and old_idx < len(self._lyrics.lines) \
                and self._lyrics.lines[old_idx].words:
            self._labels[old_idx].setText(self._line_html(old_idx))
        self._active_idx = new_idx
        for i, lbl in enumerate(self._labels):
            if i == new_idx:
                st = self._STYLE_ACTIVE
            elif i < new_idx:
                st = self._STYLE_PAST
            elif i <= new_idx + 2:
                st = self._STYLE_NEXT
            else:
                st = self._STYLE_FAR
            if lbl.styleSheet() != st:
                lbl.setStyleSheet(st)
        if time.monotonic() < self._user_scroll_until:
            return
        anchor = self._labels[new_idx] if 0 <= new_idx < len(self._labels) else self._labels[0]
        vp_h = max(1, self.viewport().height())
        target_y = max(0, anchor.y() + anchor.height() // 2 - int(vp_h * 0.45))
        sb = self.verticalScrollBar()
        if abs(sb.value() - target_y) > 6:
            self._scroll_anim.stop()
            self._scroll_anim.setStartValue(sb.value())
            self._scroll_anim.setEndValue(target_y)
            self._scroll_anim.start()
        else:
            sb.setValue(target_y)


class PowerampWaveformBar(QWidget):
    """Poweramp-inspired interactive waveform seekbar widget with subtle live playback shimmer."""
    seekRequested = Signal(int)

    def __init__(self, seed_text: str = '', parent=None):
        super().__init__(parent)
        self.setFixedHeight(32)
        self.setMinimumWidth(180)
        self.setCursor(Qt.PointingHandCursor)
        self._pos = 0
        self._dur = 0
        self._playing = False
        self._pulse_phase = 0.0
        self._bars = self._make_bars(seed_text)
        self._pulse_timer = QTimer(self)
        self._pulse_timer.timeout.connect(self._tick_pulse)

    def _tick_pulse(self):
        if not self._playing or not self.isVisible() or ui_motion.reduced_motion():
            self._pulse_timer.stop()
            return
        # Refresh at the monitor's rate but keep the shimmer speed constant by
        # scaling the phase step to the frame interval (0.24 rad per 45 ms baseline).
        interval = ui_motion.frame_interval_ms()
        self._pulse_phase = (self._pulse_phase + 0.24 * (interval / 45.0)) % 6.28318
        self.update()

    def set_playing(self, playing: bool):
        is_pl = bool(playing)
        if is_pl == self._playing:
            return
        self._playing = is_pl
        if is_pl and self.isVisible():
            self._pulse_timer.start(ui_motion.frame_interval_ms())
        else:
            self._pulse_timer.stop()
            self.update()

    def showEvent(self, event):
        super().showEvent(event)
        if self._playing and not self._pulse_timer.isActive():
            self._pulse_timer.start(ui_motion.frame_interval_ms())

    def hideEvent(self, event):
        self._pulse_timer.stop()
        super().hideEvent(event)

    def _make_bars(self, text: str) -> list[float]:
        h = hashlib.sha256((text or 'poweramp').encode('utf-8', 'replace')).digest()
        vals = []
        for i in range(60):
            b = h[i % len(h)]
            wave = 0.30 + 0.65 * ((b ^ (i * 17)) & 0xFF) / 255.0
            vals.append(min(1.0, max(0.18, wave)))
        return vals

    def set_seed(self, text: str):
        self._bars = self._make_bars(text)
        self.update()

    def set_progress(self, pos_ms: int, dur_ms: int):
        new_pos = max(0, int(pos_ms))
        new_dur = max(0, int(dur_ms))
        if new_pos == self._pos and new_dur == self._dur:
            return
        self._pos = new_pos
        self._dur = new_dur
        if self.isVisible():
            self.update()

    def _emit_from_x(self, x: float):
        if self._dur <= 0 or self.width() <= 0:
            return
        ratio = min(1.0, max(0.0, x / float(self.width())))
        self.seekRequested.emit(int(ratio * self._dur))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._emit_from_x(event.position().x())
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.LeftButton:
            self._emit_from_x(event.position().x())
        super().mouseMoveEvent(event)

    def paintEvent(self, event):
        import math
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w = max(1, self.width())
        h = max(1, self.height())
        n = len(self._bars)
        slot = w / float(n)
        bar_w = max(2.0, slot * 0.58)
        frac = (self._pos / float(self._dur)) if self._dur > 0 else 0.0
        head_idx = int(frac * n) if self._dur > 0 else -1
        played_col = QColor('#D4AF37')
        idle_col = QColor('#2c2c36')
        for idx, val in enumerate(self._bars):
            dist_head = abs(idx - head_idx)
            anim_boost = 0.0
            if self._playing and dist_head <= 4:
                anim_boost = 0.14 * max(0.0, (5 - dist_head) / 5.0) * (0.5 + 0.5 * math.sin(self._pulse_phase + idx * 0.7))
            bh = max(4.0, (h - 6) * min(1.0, val + anim_boost))
            x = idx * slot + (slot - bar_w) * 0.5
            y = (h - bh) * 0.5
            if idx == head_idx and self._playing:
                col = QColor('#ffffff')
            elif (idx / n) <= frac:
                col = played_col
            else:
                col = idle_col
            p.fillRect(int(x), int(y), int(bar_w), int(bh), col)
        p.end()


class MiniPlayer(QWidget):
    """Mini player flutuante (sempre por cima): capa, faixa e controles. Arraste para mover."""

    def __init__(self, host: 'MainWindow'):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.host = host
        self.setObjectName('mini_player')
        self.setAttribute(Qt.WA_TranslucentBackground, False)
        self.setFixedSize(360, 92)
        self.setStyleSheet(
            '#mini_player{background:#101010;border:1px solid #8C6A18;border-radius:14px;}'
            'QLabel{color:#F2F0E8;} QLabel#mini_sub{color:#929292;font-size:11px;}'
            'QPushButton{background:transparent;color:#F2F0E8;border:none;font-size:16px;}'
            'QPushButton:hover{color:#F5D76E;}'
        )
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(10)
        self.cover = QLabel('♦')
        self.cover.setFixedSize(72, 72)
        self.cover.setAlignment(Qt.AlignCenter)
        self.cover.setStyleSheet('background:#171717;border-radius:8px;color:#D4AF37;font-size:24px;')
        lay.addWidget(self.cover)
        col = QVBoxLayout()
        col.setSpacing(2)
        self.title = QLabel('')
        self.title.setStyleSheet('font-weight:800;')
        self.title.setMinimumWidth(1)
        self.sub = QLabel('')
        self.sub.setObjectName('mini_sub')
        self.sub.setMinimumWidth(1)
        col.addWidget(self.title)
        col.addWidget(self.sub)
        row = QHBoxLayout()
        row.setSpacing(4)
        for ic, tip, fn in (('prev', 'Anterior', host._play_prev_track), ('play', 'Tocar/pausar', host._toggle_play_pause),
                            ('next', 'Próxima', host._play_next_track), ('fullscreen', 'Voltar à janela principal', self._restore)):
            b = ZButton()
            b.setIcon(_make_player_icon(ic, '#ffffff', 16))
            b.setIconSize(QSize(16, 16))
            b.setToolTip(tip)
            b.setFixedSize(34, 28)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch()
        col.addLayout(row)
        lay.addLayout(col, stretch=1)
        self._drag = None
        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self.sync)

    def showEvent(self, e):
        super().showEvent(e)
        self.sync()
        self._timer.start()

    def hideEvent(self, e):
        self._timer.stop()
        super().hideEvent(e)

    def sync(self):
        h = self.host
        fm = self.title.fontMetrics()
        self.title.setText(fm.elidedText(h.bottom_title.text(), Qt.ElideRight, 250))
        self.sub.setText(self.sub.fontMetrics().elidedText(h.bottom_sub.text(), Qt.ElideRight, 250))
        pm = h.bottom_art_thumb.pixmap()
        if pm is not None and not pm.isNull():
            self.cover.setPixmap(pm.scaled(72, 72, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))
        else:
            self.cover.setText('♦')

    def _restore(self):
        self.hide()
        self.host.showNormal()
        self.host.raise_()
        self.host.activateWindow()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        if self._drag is not None and e.buttons() & Qt.LeftButton:
            self.move(e.globalPosition().toPoint() - self._drag)

    def mouseReleaseEvent(self, e):
        self._drag = None
        self.host.settings.setValue('miniPlayerPos', f'{self.x()},{self.y()}')


class AnimatedNavButton(QPushButton):
    """Sidebar navigation item with smooth 160ms wash fade and glowing left accent indicator."""

    def __init__(self, text: str, parent=None, icon_kind: str = ''):
        super().__init__(text, parent)
        self.icon_kind = icon_kind
        self.compact = False
        self._icon_cache: dict[str, QPixmap] = {}
        self._hover_t = 0.0
        self._active_t = 1.0 if self.isChecked() else 0.0
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(40)
        self._hover_anim = QPropertyAnimation(self, b'hoverProgress', self)
        self._hover_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._active_anim = QPropertyAnimation(self, b'activeProgress', self)
        self._active_anim.setEasingCurve(QEasingCurve.OutCubic)
        self.toggled.connect(self._on_toggled)

    def _get_hover(self) -> float:
        return self._hover_t

    def _set_hover(self, v: float):
        self._hover_t = float(v)
        self.update()

    hoverProgress = Property(float, _get_hover, _set_hover)

    def _get_active(self) -> float:
        return self._active_t

    def _set_active(self, v: float):
        self._active_t = float(v)
        self.update()

    activeProgress = Property(float, _get_active, _set_active)

    def _on_toggled(self, checked: bool):
        self._active_anim.stop()
        self._active_anim.setDuration(160 if checked else 130)
        self._active_anim.setStartValue(self._active_t)
        self._active_anim.setEndValue(1.0 if checked else 0.0)
        self._active_anim.start()

    def enterEvent(self, event):
        self._hover_anim.stop()
        self._hover_anim.setDuration(150)
        self._hover_anim.setStartValue(self._hover_t)
        self._hover_anim.setEndValue(1.0)
        self._hover_anim.start()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover_anim.stop()
        self._hover_anim.setDuration(130)
        self._hover_anim.setStartValue(self._hover_t)
        self._hover_anim.setEndValue(0.0)
        self._hover_anim.start()
        super().leaveEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        if self._active_t > 0.01 or self._hover_t > 0.01:
            bg_alpha = int(min(44, 16 * self._hover_t + 30 * self._active_t))
            fill_col = QColor(212, 175, 55, bg_alpha) if self._active_t > 0.1 else QColor(255, 255, 255, int(18 * self._hover_t))
            p.setPen(Qt.NoPen)
            p.setBrush(fill_col)
            p.drawRoundedRect(r, 8.0, 8.0)
        if self._active_t > 0.02:
            bar_h = max(6.0, (r.height() - 12.0) * self._active_t)
            bar_y = r.center().y() - bar_h * 0.5
            bar_col = QColor(212, 175, 55, int(255 * min(1.0, self._active_t)))
            p.setPen(Qt.NoPen)
            p.setBrush(bar_col)
            p.drawRoundedRect(QRectF(2.5, bar_y, 3.2, bar_h), 1.6, 1.6)
        txt_col = QColor('#D4AF37') if self._active_t > 0.5 else (
            QColor('#ffffff') if self._hover_t > 0.35 else QColor('#929292')
        )
        font = self.font()
        font.setBold(self._active_t > 0.5)
        p.setFont(font)
        p.setPen(txt_col)
        text_left = 14
        if self.icon_kind:
            key = txt_col.name()
            ico = self._icon_cache.get(key)
            if ico is None:
                ico = _make_line_icon(self.icon_kind, key, 20)
                self._icon_cache[key] = ico
            ix = (r.width() - 20) / 2 if self.compact else 14
            p.drawPixmap(QPointF(r.x() + ix, r.center().y() - 10), ico)
            text_left = 44
        if not self.compact:
            p.drawText(r.adjusted(text_left, 0, -8, 0), Qt.AlignVCenter | Qt.AlignLeft, self.text().replace('&&', '&'))
        p.end()


class PulsingStatusDot(QWidget):
    """Animated glowing indicator inspired by AMDNR live activity status dot."""

    def __init__(self, color_hex: str = '#D4AF37', size: int = 12, parent=None):
        super().__init__(parent)
        self._color = QColor(color_hex)
        self._phase = 1.0
        self._pulsing = False
        self.setFixedSize(size, size)
        self._anim = QPropertyAnimation(self, b'pulsePhase', self)
        self._anim.setDuration(700)
        self._anim.setStartValue(1.0)
        self._anim.setKeyValueAt(0.5, 0.25)
        self._anim.setEndValue(1.0)
        self._anim.setEasingCurve(QEasingCurve.InOutSine)
        self._anim.setLoopCount(-1)

    def _get_phase(self) -> float:
        return self._phase

    def _set_phase(self, val: float):
        self._phase = float(val)
        if self.isVisible():
            self.update()

    pulsePhase = Property(float, _get_phase, _set_phase)

    def set_state(self, color_hex: str, pulsing: bool = False):
        self._color = QColor(color_hex)
        p = bool(pulsing)
        if p != self._pulsing:
            self._pulsing = p
            if p and self.isVisible():
                self._anim.start()
            else:
                self._anim.stop()
                self._phase = 1.0
        self.update()

    def showEvent(self, event):
        super().showEvent(event)
        if self._pulsing and self._anim.state() != QPropertyAnimation.Running:
            self._anim.start()

    def hideEvent(self, event):
        self._anim.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        cx, cy = self.width() * 0.5, self.height() * 0.5
        if self._pulsing:
            halo = QColor(self._color)
            halo.setAlphaF(0.28 * self._phase)
            p.setPen(Qt.NoPen)
            p.setBrush(halo)
            p.drawEllipse(QPointF(cx, cy), cx - 0.5, cy - 0.5)
        dot = QColor(self._color)
        dot.setAlphaF(0.35 + 0.65 * self._phase if self._pulsing else 0.92)
        p.setPen(Qt.NoPen)
        p.setBrush(dot)
        p.drawEllipse(QPointF(cx, cy), 3.3, 3.3)
        p.end()


class AnimatedCoverLabel(QLabel):
    """QLabel with 220ms OutCubic crossfade transition when switching album artwork."""

    def __init__(self, text: str = '', parent=None):
        super().__init__(text, parent)
        self._prev_pix: QPixmap | None = None
        self._blend = 1.0
        self._fade_anim = QPropertyAnimation(self, b'blendProgress', self)
        self._fade_anim.setDuration(220)
        self._fade_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._fade_anim.finished.connect(self._clear_prev)

    def _get_blend(self) -> float:
        return self._blend

    def _set_blend(self, val: float):
        self._blend = float(val)
        self.update()

    blendProgress = Property(float, _get_blend, _set_blend)

    def _clear_prev(self):
        self._prev_pix = None

    def setPixmap(self, pixmap: QPixmap):
        cur = self.pixmap()
        if (
            cur is not None and not cur.isNull()
            and pixmap is not None and not pixmap.isNull()
            and cur.cacheKey() != pixmap.cacheKey()
            and self.isVisible()
        ):
            self._prev_pix = QPixmap(cur)
            self._blend = 0.0
            super().setPixmap(pixmap)
            self._fade_anim.stop()
            self._fade_anim.setStartValue(0.0)
            self._fade_anim.setEndValue(1.0)
            self._fade_anim.start()
        else:
            self._prev_pix = None
            self._blend = 1.0
            super().setPixmap(pixmap)

    def paintEvent(self, event):
        if self._prev_pix is not None and not self._prev_pix.isNull() and self._blend < 0.999:
            cur = self.pixmap()
            if cur is not None and not cur.isNull():
                p = QPainter(self)
                p.setRenderHint(QPainter.SmoothPixmapTransform)
                rect = self.rect()
                x_p = (rect.width() - self._prev_pix.width()) // 2
                y_p = (rect.height() - self._prev_pix.height()) // 2
                p.setOpacity(max(0.0, 1.0 - self._blend))
                p.drawPixmap(x_p, y_p, self._prev_pix)
                x_c = (rect.width() - cur.width()) // 2
                y_c = (rect.height() - cur.height()) // 2
                p.setOpacity(min(1.0, self._blend))
                p.drawPixmap(x_c, y_c, cur)
                p.end()
                return
        super().paintEvent(event)


class AnimatedMixCard(QFrame):
    """Interactive TIDAL card inspired by AMDNR Launcher hover border glow + slide-up action bar."""
    cardClicked = Signal(dict)
    playRequested = Signal(dict)
    downloadRequested = Signal(dict)

    def __init__(self, item_data: dict, parent=None):
        super().__init__(parent)
        self.item_data = dict(item_data or {})
        self._hover_t = 0.0
        self.setFixedSize(162, 174)
        self.setCursor(Qt.PointingHandCursor)
        self._anim = QPropertyAnimation(self, b'hoverProgress', self)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)

        vl = QVBoxLayout(self)
        vl.setContentsMargins(10, 9, 10, 8)
        vl.setSpacing(6)

        self.cover_lbl = QLabel('♫')
        self.cover_lbl.setFixedSize(142, 92)
        self.cover_lbl.setAlignment(Qt.AlignCenter)
        self.cover_lbl.setStyleSheet('background:#13151d; border-radius:8px; color:#D4AF37; font-size:26px;')
        vl.addWidget(self.cover_lbl)

        self.title_lbl = QLabel(str(self.item_data.get('title') or 'Mix TIDAL')[:22])
        self.title_lbl.setStyleSheet('font-size:12px; font-weight:800; color:#F2F0E8; background:transparent;')
        vl.addWidget(self.title_lbl)

        cnt = self.item_data.get('tracks_count') or ''
        sub_txt = f'{cnt} faixas' if cnt else 'TIDAL Mix Hi-Fi'
        self.sub_lbl = QLabel(sub_txt)
        self.sub_lbl.setStyleSheet('font-size:10px; color:#8f929e; background:transparent;')
        vl.addWidget(self.sub_lbl)

        self.act_row = QWidget(self)
        self.act_row.setStyleSheet('background: transparent;')
        ar = QHBoxLayout(self.act_row)
        ar.setContentsMargins(0, 0, 0, 0)
        ar.setSpacing(4)
        self.b_play = ZButton('▶ Tocar')
        self.b_play.setFixedHeight(24)
        self.b_play.setStyleSheet(
            'QPushButton { background:#D4AF37; color:#000000; border:none; border-radius:6px; '
            'font-size:11px; font-weight:800; padding:2px 8px; }'
            'QPushButton:hover { background:#F5D76E; }'
        )
        self.b_play.clicked.connect(lambda: self.playRequested.emit(self.item_data))
        self.b_dl = ZButton('⬇')
        self.b_dl.setFixedSize(28, 24)
        self.b_dl.setToolTip('Baixar playlist / mix em FLAC')
        self.b_dl.setStyleSheet(
            'QPushButton { background:rgba(255,255,255,0.14); color:#ffffff; border:1px solid rgba(255,255,255,0.22); '
            'border-radius:6px; font-size:11px; font-weight:800; padding:0; }'
            'QPushButton:hover { background:#ffffff; color:#000000; }'
        )
        self.b_dl.clicked.connect(lambda: self.downloadRequested.emit(self.item_data))
        ar.addWidget(self.b_play, stretch=1)
        ar.addWidget(self.b_dl)
        self.act_effect = QGraphicsOpacityEffect(self.act_row)
        self.act_effect.setOpacity(0.0)
        self.act_row.setGraphicsEffect(self.act_effect)
        self.act_row.setGeometry(10, 144, 142, 24)
        self.act_row.setVisible(False)

    def _get_hover(self) -> float:
        return self._hover_t

    def _set_hover(self, v: float):
        self._hover_t = float(v)
        self.act_row.setVisible(v > 0.05)
        self.act_effect.setOpacity(min(1.0, v))
        self.act_row.move(10, int(152 - 12 * v))
        self.sub_lbl.setVisible(v < 0.45)
        self.update()

    hoverProgress = Property(float, _get_hover, _set_hover)

    def set_cover_pixmap(self, pix: QPixmap):
        if pix is not None and not pix.isNull():
            self.cover_lbl.setPixmap(pix.scaled(142, 92, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))

    def enterEvent(self, event):
        self._anim.stop()
        self._anim.setDuration(160)
        self._anim.setStartValue(self._hover_t)
        self._anim.setEndValue(1.0)
        self._anim.start()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._anim.stop()
        self._anim.setDuration(130)
        self._anim.setStartValue(self._hover_t)
        self._anim.setEndValue(0.0)
        self._anim.start()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.cardClicked.emit(self.item_data)
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        grad = QLinearGradient(r.topLeft(), r.bottomLeft())
        grad.setColorAt(0.0, QColor(24 + int(12 * self._hover_t), 26 + int(16 * self._hover_t), 34 + int(22 * self._hover_t)))
        grad.setColorAt(1.0, QColor(12, 13, 18))
        p.setBrush(grad)
        border_col = QColor(
            int(34 + (0 - 34) * self._hover_t),
            int(36 + (229 - 36) * self._hover_t),
            int(46 + (255 - 46) * self._hover_t),
            int(165 + 90 * self._hover_t),
        )
        p.setPen(QPen(border_col, 1.0 + 0.6 * self._hover_t))
        p.drawRoundedRect(r, 10.0, 10.0)
        p.end()


class _HoverGlowFilter(QObject):
    """Attach smooth DropShadow glow intensification on CTA buttons (like AMDNR primary triggers)."""

    def __init__(self, btn: QPushButton, color_hex: str = '#D4AF37'):
        super().__init__(btn)
        self._btn = btn
        self._base_color = QColor(color_hex)
        self._t = 0.0
        self._eff = QGraphicsDropShadowEffect(btn)
        self._eff.setOffset(0, 0)
        self._eff.setBlurRadius(8)
        c0 = QColor(self._base_color)
        c0.setAlpha(0)
        self._eff.setColor(c0)
        btn.setGraphicsEffect(self._eff)
        self._anim = QPropertyAnimation(self, b'glowStrength', self)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        btn.installEventFilter(self)

    def _get_s(self) -> float:
        return self._t

    def _set_s(self, v: float):
        self._t = float(v)
        c = QColor(self._base_color)
        c.setAlpha(int(145 * min(1.0, max(0.0, self._t))))
        self._eff.setColor(c)
        self._eff.setBlurRadius(8.0 + 12.0 * self._t)

    glowStrength = Property(float, _get_s, _set_s)

    def eventFilter(self, obj, event):
        et = event.type()
        if et == QEvent.Enter and self._btn.isEnabled():
            self._anim.stop()
            self._anim.setDuration(150)
            self._anim.setStartValue(self._t)
            self._anim.setEndValue(1.0)
            self._anim.start()
        elif et in (QEvent.Leave, QEvent.EnabledChange) and (not self._btn.isEnabled() or et == QEvent.Leave):
            self._anim.stop()
            self._anim.setDuration(140)
            self._anim.setStartValue(self._t)
            self._anim.setEndValue(0.0)
            self._anim.start()
        return False


def _attach_hover_glow(btn: QPushButton, color_hex: str = '#D4AF37') -> None:
    if QApplication.platformName() == 'offscreen':
        return
    btn._glow_filter = _HoverGlowFilter(btn, color_hex=color_hex)


class BgWorker(QThread):
    """Run network/auth/scan tasks off the UI thread."""
    done = Signal(object, object)

    def __init__(self, func, parent=None):
        super().__init__(parent)
        self.func = func

    def run(self):
        try:
            self.done.emit(self.func(), None)
        except Exception as exc:
            self.done.emit(None, str(exc))


class TidalTokenDialog(QDialog):
    """Manage TIDAL authentication: direct HTTPS OAuth browser login OR pasted Bearer/JSON token."""
    tokenUpdated = Signal()

    def __init__(self, host: 'MainWindow'):
        super().__init__(host)
        self.host = host
        self._workers: set[BgWorker] = set()
        self._cancel_poll = False
        self.setWindowTitle('Token TIDAL (FLAC Hi-Res 24-bit / 192 kHz)')
        self.setMinimumWidth(560)
        self._build()
        self._refresh_status()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        self.status_banner = QLabel('Verificando token TIDAL...')
        self.status_banner.setObjectName('pillwarn')
        self.status_banner.setWordWrap(True)
        layout.addWidget(self.status_banner)

        oauth_card = QFrame()
        oauth_card.setObjectName('card')
        ol = QVBoxLayout(oauth_card)
        ol.setContentsMargins(14, 12, 14, 12)
        ol.setSpacing(8)
        t1 = QLabel('<b>Opção 1 — Login rápido no navegador (OAuth2 TIDAL)</b>')
        t1.setWordWrap(True)
        ol.addWidget(t1)
        d1 = QLabel(
            'Abre a página oficial do TIDAL no navegador para autorizar sua conta automaticamente, '
            'gravando o token na pasta isolada do aplicativo.'
        )
        d1.setObjectName('sub')
        d1.setWordWrap(True)
        ol.addWidget(d1)
        row1 = QHBoxLayout()
        self.browser_btn = ZButton('⚡ Conectar TIDAL 1-Clique (FLAC 16-bit + Hi-Res Híbrido)')
        self.browser_btn.setObjectName('primary')
        self.browser_btn.clicked.connect(self._start_browser_auth)
        row1.addWidget(self.browser_btn)
        self.cancel_poll_btn = ZButton('Cancelar espera')
        self.cancel_poll_btn.clicked.connect(self._stop_polling)
        row1.addWidget(self.cancel_poll_btn)
        ol.addLayout(row1)
        self.device_lbl = QLabel('')
        self.device_lbl.setObjectName('sub')
        self.device_lbl.setWordWrap(True)
        ol.addWidget(self.device_lbl)

        pkce_row = QHBoxLayout()
        self.pkce_btn = ZButton('💎 Login Completo PKCE (16-bit + 24-bit Hi-Res em 1 Token)')
        self.pkce_btn.clicked.connect(self._start_pkce_auth)
        pkce_row.addWidget(self.pkce_btn)
        self.pkce_url_input = QLineEdit()
        self.pkce_url_input.setPlaceholderText('Cole aqui a URL final https://tidal.com/android/login/auth?code=...')
        self.pkce_url_input.setVisible(False)
        pkce_row.addWidget(self.pkce_url_input, stretch=1)
        self.pkce_confirm_btn = ZButton('Confirmar PKCE')
        self.pkce_confirm_btn.setObjectName('primary')
        self.pkce_confirm_btn.setVisible(False)
        self.pkce_confirm_btn.clicked.connect(self._finish_pkce_auth)
        pkce_row.addWidget(self.pkce_confirm_btn)
        ol.addLayout(pkce_row)
        layout.addWidget(oauth_card)

        manual_card = QFrame()
        manual_card.setObjectName('card')
        ml = QVBoxLayout(manual_card)
        ml.setContentsMargins(14, 12, 14, 12)
        ml.setSpacing(8)
        t2 = QLabel('<b>Opção 2 — Colar Token TIDAL (Bearer / Web / auth.json / tiddl.json)</b>')
        t2.setWordWrap(True)
        ml.addWidget(t2)
        d2 = QLabel(
            'Cole o token copiado do navegador ("Bearer eyJ..." ou só "eyJ...") ou o conteúdo JSON do auth.json / tiddl.json. '
            'UID, País e Expiração são extraídos automaticamente do JWT.'
        )
        d2.setObjectName('sub')
        d2.setWordWrap(True)
        ml.addWidget(d2)

        form = QFormLayout()
        tok_row = QHBoxLayout()
        self.token_input = QLineEdit()
        self.token_input.setPlaceholderText('Bearer eyJ... ou {"token":"..."}')
        tok_row.addWidget(self.token_input, stretch=1)
        paste_btn = ZButton('Colar')
        paste_btn.clicked.connect(lambda: self.token_input.setText(QApplication.clipboard().text().strip()))
        tok_row.addWidget(paste_btn)
        form.addRow('Token / Bearer:', tok_row)

        self.refresh_input = QLineEdit()
        self.refresh_input.setPlaceholderText('Opcional (refresh_token)')
        form.addRow('Refresh Token:', self.refresh_input)

        meta_row = QHBoxLayout()
        self.user_id_input = QLineEdit()
        self.user_id_input.setPlaceholderText('User ID (automático)')
        self.country_input = QLineEdit()
        self.country_input.setPlaceholderText('País (ex: BR)')
        self.country_input.setMaximumWidth(95)
        meta_row.addWidget(self.user_id_input, stretch=1)
        meta_row.addWidget(QLabel('País:'))
        meta_row.addWidget(self.country_input)
        form.addRow('Conta / País:', meta_row)

        self.client_auth_input = QLineEdit(get_tiddl_auth_client())
        self.client_auth_input.setPlaceholderText('Opcional: client_id;client_secret (TIDDL_AUTH)')
        form.addRow('TIDDL_AUTH:', self.client_auth_input)
        ml.addLayout(form)

        act_row = QHBoxLayout()
        self.save_btn = ZButton('Validar e Salvar Token')
        self.save_btn.setObjectName('primary')
        self.save_btn.clicked.connect(self._validate_and_save)
        act_row.addWidget(self.save_btn)
        import_btn = ZButton('Importar JSON...')
        import_btn.clicked.connect(self._import_json)
        act_row.addWidget(import_btn)
        clear_btn = ZButton('Desconectar')
        clear_btn.clicked.connect(self._clear_token)
        act_row.addWidget(clear_btn)
        ml.addLayout(act_row)
        layout.addWidget(manual_card)

        close_row = QHBoxLayout()
        close_row.addStretch()
        close_btn = ZButton('Fechar')
        close_btn.clicked.connect(self.accept)
        close_row.addWidget(close_btn)
        layout.addLayout(close_row)

    def _stop_polling(self):
        self._cancel_poll = True
        self.browser_btn.setEnabled(True)
        self.device_lbl.setText('Aguardando login cancelado.')

    def _refresh_status(self):
        info = read_tidal_token_info()
        if info.get('connected'):
            uid = info.get('user_id') or 'ativo'
            cc = info.get('country_code') or 'BR'
            if info.get('lossless_16_blocked'):
                self.status_banner.setObjectName('pillwarn')
                self.status_banner.setText(
                    f'⚠ Token TIDAL antigo (Conta {uid} • {cc}): só baixa 24-bit Hi-Res e faixas 16-bit vêm M4A.\n'
                    'Clique em "Conectar TIDAL 1-Clique" acima para destravar FLAC em 100% do catálogo (preservando 24-bit).'
                )
            elif info.get('hires_token'):
                self.status_banner.setObjectName('pill')
                self.status_banner.setText(f'Token Híbrido TIDAL ativo (FLAC 16-bit + 24-bit Hi-Res) — Conta: {uid} ({cc})')
            else:
                self.status_banner.setObjectName('pill')
                self.status_banner.setText(f'Token TIDAL FLAC ativo — Conta: {uid} ({cc})')
        else:
            self.status_banner.setObjectName('pillwarn')
            self.status_banner.setText('Nenhum token TIDAL salvo — faça login ou cole o Token abaixo para baixar FLAC.')
        self.status_banner.style().unpolish(self.status_banner)
        self.status_banner.style().polish(self.status_banner)

    def _start_pkce_auth(self):
        self._pkce_state = tidal_pkce_start()
        self.pkce_url_input.clear()
        self.pkce_url_input.setVisible(True)
        self.pkce_confirm_btn.setVisible(True)
        self.device_lbl.setText(
            '1) Faça login no TIDAL no navegador.\n'
            '2) Após concluir, copie a URL da barra de endereços (https://tidal.com/android/login/auth?code=...) '
            'e cole no campo acima, depois clique em "Confirmar PKCE".'
        )
        QDesktopServices.openUrl(QUrl(self._pkce_state['url']))

    def _finish_pkce_auth(self):
        st = getattr(self, '_pkce_state', None)
        redir = self.pkce_url_input.text().strip()
        if not st or not redir:
            QMessageBox.warning(self, APP, 'Abra o login PKCE primeiro e cole a URL com ?code=...')
            return
        self.pkce_confirm_btn.setEnabled(False)
        self.device_lbl.setText('Validando login PKCE junto ao TIDAL...')

        def task():
            return tidal_pkce_exchange(redir, st['code_verifier'], st['client_unique_key'])

        def done(tok, err):
            self.pkce_confirm_btn.setEnabled(True)
            if err or not tok:
                self.device_lbl.setText('Erro no PKCE: ' + str(err))
                return
            user_obj = tok.get('user') or {}
            save_tidal_token(
                app_data() / 'tiddl', self.host.choose_base(),
                str(tok['access_token']), str(tok.get('refresh_token') or ''),
                str(user_obj.get('userId') or ''), str(user_obj.get('countryCode') or 'BR'),
                int(time.time()) + int(tok.get('expires_in') or 3600),
                str(self.host.quality.currentData()),
                self.host.covers.isChecked(),
                self.host._current_threads(),
            )
            self.pkce_url_input.setVisible(False)
            self.pkce_confirm_btn.setVisible(False)
            self.device_lbl.setText('Login PKCE salvo com sucesso (FLAC 16-bit + 24-bit Hi-Res)!')
            self._refresh_status()
            self.tokenUpdated.emit()

        self._run_bg(task, done)

    def _run_bg(self, fn, on_done):
        job = BgWorker(fn, self)
        self._workers.add(job)
        job.done.connect(on_done)
        job.finished.connect(lambda: (self._workers.discard(job), job.deleteLater()))
        job.start()

    def _start_browser_auth(self):
        self.browser_btn.setEnabled(False)
        self._cancel_poll = False
        self.device_lbl.setText('Solicitando código de autorização ao TIDAL...')
        custom_auth = self.client_auth_input.text().strip()
        if custom_auth and ';' in custom_auth:
            save_tiddl_auth_client(custom_auth)

        def step():
            return tidal_device_authorize(custom_auth)

        def ready(dev, err):
            if err or not dev:
                self.browser_btn.setEnabled(True)
                self.device_lbl.setText('Falha ao iniciar login no navegador: ' + str(err))
                return
            uri_raw = str(dev.get('verificationUriComplete') or dev.get('verificationUri') or '')
            uri = uri_raw if uri_raw.startswith('http') else f'https://{uri_raw}'
            code = str(dev.get('userCode') or '')
            dev_code = str(dev.get('deviceCode') or '')
            expires_in = int(dev.get('expiresIn') or 300)
            interval = max(2, int(dev.get('interval') or 3))
            self.device_lbl.setText(f'Acesse: {uri}\nCódigo: {code}\nAguardando você autorizar no navegador...')
            QDesktopServices.openUrl(QUrl(uri))

            def poll():
                deadline = time.time() + expires_in
                while not self._cancel_poll and time.time() < deadline:
                    time.sleep(interval)
                    tok = tidal_poll_device_token(dev_code, custom_auth)
                    if tok and tok.get('access_token'):
                        return tok
                raise ValueError('Tempo limite expirado ou cancelado.')

            def poll_done(tok, poll_err):
                self.browser_btn.setEnabled(True)
                if poll_err or not tok:
                    self.device_lbl.setText('Login não concluído: ' + str(poll_err))
                    return
                user_obj = tok.get('user') or {}
                root = self.host.choose_base()
                save_tidal_token(
                    app_data() / 'tiddl', root,
                    str(tok['access_token']), str(tok.get('refresh_token') or ''),
                    str(user_obj.get('userId') or ''), str(user_obj.get('countryCode') or 'BR'),
                    int(time.time()) + int(tok.get('expires_in') or 3600),
                    str(self.host.quality.currentData()),
                    self.host.covers.isChecked(),
                    self.host._current_threads(),
                )
                self.device_lbl.setText('Autorizado e token TIDAL salvo com sucesso!')
                self._refresh_status()
                self.tokenUpdated.emit()

            self._run_bg(poll, poll_done)

        self._run_bg(step, ready)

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
            return validate_tidal_access_token(token)

        def done(session, err):
            self.save_btn.setEnabled(True)
            if err:
                if '401' in str(err) or '403' in str(err):
                    QMessageBox.warning(self, 'Token TIDAL inválido', str(err))
                    self.device_lbl.setText(str(err))
                    return
                ans = QMessageBox.question(
                    self, 'Validação TIDAL',
                    f'Não foi possível validar online:\n{err}\n\nDeseja salvar mesmo assim?',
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
                app_data() / 'tiddl', root,
                token, refresh, final_uid, final_cc, exp,
                str(self.host.quality.currentData()),
                self.host.covers.isChecked(),
                self.host._current_threads(),
            )
            self.token_input.clear()
            self.refresh_input.clear()
            self.device_lbl.setText(f'Token TIDAL salvo! Conta: {final_uid or "?"} ({final_cc})')
            self._refresh_status()
            self.tokenUpdated.emit()

        self._run_bg(task, done)

    def _clear_token(self):
        clear_tidal_token(app_data() / 'tiddl')
        self.token_input.clear()
        self.refresh_input.clear()
        self.user_id_input.clear()
        self.country_input.clear()
        self.device_lbl.setText('Token TIDAL removido.')
        self._refresh_status()
        self.tokenUpdated.emit()

    def closeEvent(self, event):
        self._cancel_poll = True
        super().closeEvent(event)


class PlaylistPreviewDialog(QDialog):
    """Preview playlist/album tracks, select individual songs, and optionally match Spotify -> TIDAL FLAC."""

    def __init__(self, host: 'MainWindow', url: str):
        super().__init__(host)
        self.host = host
        self.url = url
        self.tracks: list[dict] = []
        self._workers: set[BgWorker] = set()
        self.selected_urls: list[str] = []
        self.setWindowTitle('Pré-visualizar & Selecionar Faixas')
        self.resize(840, 560)
        self._build()
        self._load_preview()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        self.header_lbl = QLabel('Carregando faixas...')
        self.header_lbl.setStyleSheet('font-size:15px; font-weight:800;')
        self.header_lbl.setWordWrap(True)
        layout.addWidget(self.header_lbl)

        bar = QHBoxLayout()
        self.select_all_chk = ZCheckBox('Selecionar todas')
        self.select_all_chk.setChecked(True)
        self.select_all_chk.toggled.connect(self._set_all_checked)
        bar.addWidget(self.select_all_chk)
        self.filter_input = QLineEdit()
        self.filter_input.setPlaceholderText('Filtrar por título ou artista...')
        self.filter_input.textChanged.connect(self._apply_filter)
        bar.addWidget(self.filter_input, stretch=1)
        self.match_tidal_btn = ZButton('💎 Converter → TIDAL FLAC (ISRC)')
        self.match_tidal_btn.clicked.connect(self._match_tidal_flac)
        bar.addWidget(self.match_tidal_btn)
        layout.addLayout(bar)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(['✓', 'Faixa', 'Artista', 'Qualidade / Fonte'])
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Interactive)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Interactive)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.table.setColumnWidth(1, 300)
        self.table.setColumnWidth(2, 220)
        layout.addWidget(self.table, stretch=1)

        foot = QHBoxLayout()
        self.status_lbl = QLabel('')
        self.status_lbl.setObjectName('sub')
        foot.addWidget(self.status_lbl, stretch=1)
        b_cancel = ZButton('Cancelar')
        b_cancel.clicked.connect(self.reject)
        self.dl_sel_btn = ZButton('⬇ Baixar Selecionadas')
        self.dl_sel_btn.setObjectName('primary')
        self.dl_sel_btn.setEnabled(False)
        self.dl_sel_btn.clicked.connect(self._confirm)
        foot.addWidget(b_cancel)
        foot.addWidget(self.dl_sel_btn)
        layout.addLayout(foot)

    def _run_bg(self, fn, on_done):
        job = BgWorker(fn, self)
        self._workers.add(job)
        job.done.connect(on_done)
        job.finished.connect(lambda: (self._workers.discard(job), job.deleteLater()))
        job.start()

    def _load_preview(self):
        info = read_tidal_token_info()
        tok = info.get('token') or ''
        cc = info.get('country_code') or 'BR'
        spot = executable('spotdl')
        ytd = executable('yt-dlp')

        def task():
            t0 = time.perf_counter()
            res = fetch_playlist_preview(self.url, tidal_token=tok, country_code=cc, spotdl_bin=spot, ytdlp_bin=ytd)
            log_perf('PREVIEW_DONE', source=res.get('source', ''), tracks=len(res.get('tracks') or []), ms=int((time.perf_counter() - t0) * 1000))
            return res

        def done(data, err):
            if err or not data:
                self.header_lbl.setText('Não foi possível carregar pré-visualização')
                self.status_lbl.setText(str(err))
                return
            self.tracks = data.get('tracks') or []
            src = data.get('source') or ''
            self.preview_title = str(data.get('title') or src)
            self.header_lbl.setText(f'{self.preview_title} • {len(self.tracks)} faixa(s)')
            if data.get('note'):
                self.status_lbl.setText(str(data['note']))
            self.match_tidal_btn.setVisible(src != 'TIDAL' and bool(tok))
            self._populate()
            self.dl_sel_btn.setEnabled(bool(self.tracks))

        self._run_bg(task, done)

    def _populate(self):
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(0)
            for tr in self.tracks:
                r = self.table.rowCount()
                self.table.insertRow(r)
                chk = QTableWidgetItem()
                chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
                chk.setCheckState(Qt.Checked)
                chk.setData(Qt.UserRole, tr)
                self.table.setItem(r, 0, chk)
                self.table.setItem(r, 1, QTableWidgetItem(str(tr.get('title') or '')))
                self.table.setItem(r, 2, QTableWidgetItem(str(tr.get('artist') or '')))
                self.table.setItem(r, 3, QTableWidgetItem(str(tr.get('quality') or '')))
        finally:
            self.table.setUpdatesEnabled(True)

    def closeEvent(self, event):
        for w in list(self._workers):
            w.wait(1500)
        super().closeEvent(event)

    def _apply_filter(self, txt: str):
        q = txt.strip().lower()
        for r in range(self.table.rowCount()):
            t = (self.table.item(r, 1).text() + ' ' + self.table.item(r, 2).text()).lower()
            self.table.setRowHidden(r, bool(q and q not in t))

    def _set_all_checked(self, checked: bool):
        state = Qt.Checked if checked else Qt.Unchecked
        for r in range(self.table.rowCount()):
            if not self.table.isRowHidden(r):
                self.table.item(r, 0).setCheckState(state)

    def _match_tidal_flac(self):
        info = read_tidal_token_info()
        tok = info.get('token') or ''
        cc = info.get('country_code') or 'BR'
        if not tok:
            QMessageBox.warning(self, APP, 'Configure o Token TIDAL primeiro.')
            return
        self.match_tidal_btn.setEnabled(False)
        self.dl_sel_btn.setEnabled(False)
        self.status_lbl.setText('Buscando equivalentes FLAC no TIDAL por ISRC/título...')

        def task():
            t0 = time.perf_counter()
            upgraded, cnt = match_tracks_to_tidal_flac(self.tracks, tok, cc)
            log_perf('MATCH_DONE', matched=cnt, total=len(upgraded), ms=int((time.perf_counter() - t0) * 1000))
            return upgraded, cnt

        def done(res, err):
            self.match_tidal_btn.setEnabled(True)
            self.dl_sel_btn.setEnabled(bool(self.tracks))
            if err or not res:
                self.status_lbl.setText('Erro na busca TIDAL: ' + str(err))
                return
            self.tracks, matched = res
            self._populate()
            self.status_lbl.setText(f'{matched} de {len(self.tracks)} faixa(s) convertida(s) para TIDAL FLAC!')

        self._run_bg(task, done)

    def _confirm(self):
        if self._workers:
            QMessageBox.information(self, APP, 'Aguarde o carregamento ou conversão terminar antes de iniciar o download.')
            return
        entries: list[tuple[str, str]] = []
        seen: set[str] = set()
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            if it and it.checkState() == Qt.Checked:
                tr = it.data(Qt.UserRole) or {}
                u = str(tr.get('url') or '').strip()
                if u and u not in seen:
                    seen.add(u)
                    title = str(tr.get('title') or '').strip()
                    art = str(tr.get('artist') or '').strip()
                    disp = f'{art} - {title}' if (art and title) else (title or u)
                    entries.append((u, disp))
        self.selected_entries = entries
        self.selected_urls = [u for u, _ in entries]
        if not self.selected_urls:
            QMessageBox.information(self, APP, 'Selecione ao menos uma faixa.')
            return
        self.accept()


class _WindowsMediaKeyFilter(QAbstractNativeEventFilter):
    """Handle global hardware keyboard media keys (Play/Pause, Next, Previous, Stop) on Windows."""

    _HOTKEYS = {
        9001: 0xB3,  # VK_MEDIA_PLAY_PAUSE
        9002: 0xB0,  # VK_MEDIA_NEXT_TRACK
        9003: 0xB1,  # VK_MEDIA_PREV_TRACK
        9004: 0xB2,  # VK_MEDIA_STOP
    }

    def __init__(self, window: 'MainWindow'):
        super().__init__()
        self.window = window
        self._registered: list[int] = []
        self._hwnd: int = 0

    def register(self, hwnd: int):
        if os.name != 'nt' or not hwnd or self._registered:
            return
        try:
            import ctypes
            user32 = ctypes.windll.user32
            self._hwnd = int(hwnd)
            for hid, vk in self._HOTKEYS.items():
                if user32.RegisterHotKey(self._hwnd, hid, 0, vk):
                    self._registered.append(hid)
        except Exception:
            pass

    def unregister(self):
        if os.name != 'nt' or not self._hwnd or not self._registered:
            return
        try:
            import ctypes
            user32 = ctypes.windll.user32
            for hid in self._registered:
                user32.UnregisterHotKey(self._hwnd, hid)
        except Exception:
            pass
        self._registered.clear()

    def nativeEventFilter(self, eventType, message):
        if os.name == 'nt' and bytes(eventType) == b'windows_generic_MSG':
            try:
                import ctypes
                from ctypes import wintypes
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == 0x0312:  # WM_HOTKEY
                    hid = int(msg.wParam)
                    if hid == 9001:
                        QTimer.singleShot(0, self.window._toggle_play_pause)
                        return True, 0
                    if hid == 9002:
                        QTimer.singleShot(0, self.window._play_next_track)
                        return True, 0
                    if hid == 9003:
                        QTimer.singleShot(0, self.window._play_prev_track)
                        return True, 0
                    if hid == 9004:
                        QTimer.singleShot(0, self.window.player.stop)
                        return True, 0
            except Exception:
                pass
        return False, 0


class SimilarTracksDialog(QDialog):
    """Curated TIDAL similar tracks/artists prompt before downloading a playlist."""

    def __init__(self, host: 'MainWindow', suggestions: list[dict]):
        super().__init__(host)
        self.suggestions = suggestions
        self.selected_tracks: list[dict] = []
        self.setWindowTitle('Curadoria TIDAL — Artistas e Músicas Parecidas')
        self.resize(780, 480)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        hdr = QLabel('✨ Achei artistas e faixas parecidas que talvez você goste — posso adicionar ao download?')
        hdr.setStyleSheet('font-size:15px; font-weight:800; color:#D4AF37;')
        hdr.setWordWrap(True)
        layout.addWidget(hdr)

        sub = QLabel('Curadoria baseada no catálogo TIDAL para expandir sua playlist offline / Poweramp:')
        sub.setObjectName('sub')
        layout.addWidget(sub)

        bar = QHBoxLayout()
        chk_all = ZCheckBox('Selecionar todas')
        chk_all.setChecked(True)
        chk_all.toggled.connect(self._toggle_all)
        bar.addWidget(chk_all)
        bar.addStretch()
        layout.addLayout(bar)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(['✓', 'Faixa', 'Artista', 'Álbum', 'Qualidade'])
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Interactive)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeToContents)
        for tr in suggestions:
            r = self.table.rowCount()
            self.table.insertRow(r)
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            chk.setCheckState(Qt.Checked)
            chk.setData(Qt.UserRole, tr)
            self.table.setItem(r, 0, chk)
            self.table.setItem(r, 1, QTableWidgetItem(str(tr.get('title') or '')))
            self.table.setItem(r, 2, QTableWidgetItem(str(tr.get('artist') or '')))
            self.table.setItem(r, 3, QTableWidgetItem(str(tr.get('album') or '')))
            self.table.setItem(r, 4, QTableWidgetItem(str(tr.get('quality') or 'LOSSLESS')))
        layout.addWidget(self.table, stretch=1)

        foot = QHBoxLayout()
        b_skip = ZButton('Pular sugestões')
        b_skip.clicked.connect(self.reject)
        b_add = ZButton('✨ Adicionar Selecionadas ao Download')
        b_add.setObjectName('primary')
        b_add.clicked.connect(self._confirm)
        foot.addStretch()
        foot.addWidget(b_skip)
        foot.addWidget(b_add)
        layout.addLayout(foot)

    def _toggle_all(self, checked: bool):
        st = Qt.Checked if checked else Qt.Unchecked
        for r in range(self.table.rowCount()):
            self.table.item(r, 0).setCheckState(st)

    def _confirm(self):
        out = []
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            if it and it.checkState() == Qt.Checked:
                tr = it.data(Qt.UserRole)
                if tr:
                    out.append(tr)
        self.selected_tracks = out
        self.accept()


class DeviceSendDialog(QDialog):
    """Send library folder directly to MTP phone (e.g. Samsung S25+), USB drive, or Huawei Watch Fit 5 MP3."""

    def __init__(self, host: 'MainWindow', src_dir: Path, files: list[Path]):
        super().__init__(host)
        self.host = host
        self.src_dir = src_dir
        self.files = files
        self.mtp_targets: list[dict] = []
        self.chosen_mode = 'mtp'  # 'mtp' | 'fs'
        self.chosen_chain: list[str] = []
        self.chosen_subfolder = ''
        self.chosen_fs_dir = ''
        self.chosen_format = 'orig'
        self.create_m3u8 = True
        self.setWindowTitle('📲 Enviar para Celular (S25 / MTP) • Poweramp • Relógio Fit 5')
        self.resize(620, 460)
        self._build()
        self._reload_devices()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        info = QLabel(f'Origem: <b>{self.src_dir.name}</b> ({len(self.files)} música(s))')
        layout.addWidget(info)

        self.rb_mtp = ZRadioButton('📱 Celular Android / Dispositivo USB (MTP — ex.: S25+ de Felipe)')
        self.rb_mtp.setChecked(True)
        layout.addWidget(self.rb_mtp)

        mtp_box = QFrame()
        mtp_box.setObjectName('card')
        ml = QGridLayout(mtp_box)
        ml.setContentsMargins(10, 10, 10, 10)
        ml.setSpacing(8)
        ml.addWidget(QLabel('Dispositivo / Armazenamento:'), 0, 0)
        self.dev_combo = ZComboBox()
        self.dev_combo.currentIndexChanged.connect(self._on_device_changed)
        ml.addWidget(self.dev_combo, 0, 1)
        ref_btn = ZButton('🔄 Atualizar')
        ref_btn.clicked.connect(self._reload_devices)
        ml.addWidget(ref_btn, 0, 2)

        ml.addWidget(QLabel('Pasta no Celular:'), 1, 0)
        self.sub_combo = ZComboBox()
        ml.addWidget(self.sub_combo, 1, 1, 1, 2)

        ml.addWidget(QLabel('Subpasta da playlist (opcional):'), 2, 0)
        self.sub_name_input = QLineEdit(self.src_dir.name if self.src_dir.name.startswith('DOWNLOAD FEITO') else 'MusicLibraryManager')
        self.sub_name_input.setPlaceholderText('Ex.: Tudao (deixe vazio para copiar direto em Music)')
        ml.addWidget(self.sub_name_input, 2, 1, 1, 2)
        layout.addWidget(mtp_box)

        self.rb_fs = ZRadioButton('📁 Pasta normal no PC / Pendrive / Cartão SD (com letra C:\\, D:\\, E:\\)')
        layout.addWidget(self.rb_fs)
        fs_row = QHBoxLayout()
        self.fs_input = QLineEdit(str(self.host.settings.value('lastDeviceDir', str(Path.home()))))
        fs_row.addWidget(self.fs_input, stretch=1)
        fs_btn = ZButton('Escolher Pasta...')
        fs_btn.clicked.connect(self._pick_fs)
        fs_row.addWidget(fs_btn)
        layout.addLayout(fs_row)

        fmt_row = QHBoxLayout()
        fmt_row.addWidget(QLabel('Formato de envio:'))
        self.fmt_combo = ZComboBox()
        self.fmt_combo.addItem('Manter originais (FLAC Hi-Res / M4A • ideal Poweramp)', 'orig')
        self.fmt_combo.addItem('⌚ Converter p/ Relógio (MP3 256 kbps • Huawei Fit 5 / Universal)', 'mp3_watch')
        self.fmt_combo.addItem('📱 Compactar p/ Celular (Opus 160 kbps • menor espaço)', 'opus')
        fmt_row.addWidget(self.fmt_combo, stretch=1)
        layout.addLayout(fmt_row)

        self.m3u_chk = ZCheckBox('🎧 Criar playlist .m3u8 (pronta para importar no Poweramp)')
        self.m3u_chk.setChecked(True)
        layout.addWidget(self.m3u_chk)

        foot = QHBoxLayout()
        foot.addStretch()
        b_cancel = ZButton('Cancelar')
        b_cancel.clicked.connect(self.reject)
        b_send = ZButton('📲 Enviar Agora')
        b_send.setObjectName('primary')
        b_send.clicked.connect(self._accept)
        foot.addWidget(b_cancel)
        foot.addWidget(b_send)
        layout.addLayout(foot)

    def _reload_devices(self):
        self.dev_combo.blockSignals(True)
        self.dev_combo.clear()
        self.mtp_targets = list_mtp_targets()
        if not self.mtp_targets:
            self.dev_combo.addItem('Nenhum celular MTP detectado (desbloqueie e ative Transferência de arquivos)', [])
            self.rb_fs.setChecked(True)
        else:
            for d in self.mtp_targets:
                self.dev_combo.addItem(f'📱 {d["label"]}', d['chain'])
            self.rb_mtp.setChecked(True)
        self.dev_combo.blockSignals(False)
        self._on_device_changed()

    def _on_device_changed(self):
        self.sub_combo.clear()
        chain = self.dev_combo.currentData() or []
        if not chain:
            return
        subs = list_mtp_subfolders(chain)
        for s in subs:
            self.sub_combo.addItem(s['name'], s['chain'])
        mus_idx = self.sub_combo.findText('Music', Qt.MatchFixedString)
        if mus_idx >= 0:
            self.sub_combo.setCurrentIndex(mus_idx)
        elif self.sub_combo.count() == 0:
            self.sub_combo.addItem('(Raiz do armazenamento)', chain)

    def _pick_fs(self):
        d = QFileDialog.getExistingDirectory(self, 'Escolher pasta de destino', self.fs_input.text() or str(Path.home()))
        if d:
            self.fs_input.setText(d)
            self.rb_fs.setChecked(True)

    def _accept(self):
        self.chosen_format = str(self.fmt_combo.currentData() or 'orig')
        self.create_m3u8 = self.m3u_chk.isChecked()
        if self.rb_mtp.isChecked():
            chain = self.sub_combo.currentData() or self.dev_combo.currentData() or []
            if not chain:
                QMessageBox.warning(self, APP, 'Nenhum dispositivo MTP selecionado. Clique em Atualizar ou escolha uma pasta no PC.')
                return
            self.chosen_mode = 'mtp'
            self.chosen_chain = list(chain)
            self.chosen_subfolder = self.sub_name_input.text().strip()
        else:
            p = self.fs_input.text().strip()
            if not p:
                QMessageBox.warning(self, APP, 'Escolha uma pasta de destino.')
                return
            self.chosen_mode = 'fs'
            self.chosen_fs_dir = p
        self.accept()


class NativeDownloadWorker(QThread):
    """Run TIDAL / yt-dlp / spotDL + post-processing off the UI thread with zero CMD windows."""
    progress_sig = Signal(int, dict)
    log_sig = Signal(str)
    finished_sig = Signal(int, dict)

    def __init__(self, row: int, cfg: dict, parent=None):
        super().__init__(parent)
        self.row = row
        self.cfg = cfg
        self.proc: subprocess.Popen | None = None

    def abort_process_tree(self):
        p = self.proc
        if p is not None and p.poll() is None:
            try:
                if os.name == 'nt':
                    subprocess.run(
                        ['taskkill', '/F', '/T', '/PID', str(p.pid)],
                        capture_output=True, creationflags=NO_WINDOW, timeout=4,
                    )
                else:
                    p.kill()
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    def run(self):
        c = self.cfg
        svc = c['svc']
        url = c['url']
        target_dir = Path(c['target_dir'])
        staging_dir = Path(c['staging_dir'])
        flat_mode = c['flat_mode']
        pause_ev = c['pause_event']
        cancel_ev = c['cancel_event']
        ffmpeg_bin = c.get('ffmpeg_bin')

        exit_code = 0
        result_title = c.get('display_name') or url
        failed_items: list[dict] = []
        recent: list[Path] = []
        t_job0 = time.perf_counter()
        log_q = c.get('log_queue')
        prog_q = c.get('progress_queue')
        done_q = c.get('done_queue')

        def emit_log(msg: str):
            if log_q is not None:
                log_q.put(str(msg))
            else:
                self.log_sig.emit(str(msg))

        def emit_prog(d: dict):
            if prog_q is not None:
                prog_q.put((self.row, dict(d)))
            else:
                self.progress_sig.emit(self.row, d)

        log_perf('JOB_START', row=self.row, svc=svc, batch=len(c.get('batch_urls') or c.get('batch_tracks') or []), url=url[:100])
        fallback_q = 'mp3_watch' if c.get('spot_quality') == 'mp3_watch' else ('m4a_raw' if c.get('spot_quality') == 'tidal_flac' else c.get('spot_quality', 'm4a_raw'))
        eff_tidal_q = 'high' if c.get('tidal_quality') == 'mp3_watch' else c.get('tidal_quality', 'max')

        def run_ytdlp(target_url: str, with_progress: bool = False, track_meta: dict | None = None):
            return download_ytdlp_native(
                url=target_url,
                svc=svc,
                out_dir=staging_dir,
                quality_key=fallback_q,
                rename_preset=c.get('preset', 'flat_artist'),
                ffmpeg_bin=ffmpeg_bin,
                pause_event=pause_ev,
                cancel_event=cancel_ev,
                on_progress=emit_prog if with_progress else None,
                on_log=emit_log,
                track_meta=track_meta,
            )

        try:
            if svc == 'TIDAL' and c.get('tidal_token'):
                res = download_tidal_resource_native(
                    url=url,
                    token=c['tidal_token'],
                    user_id=c.get('tidal_uid', ''),
                    country_code=c.get('tidal_cc', 'BR'),
                    out_dir=staging_dir,
                    quality=eff_tidal_q,
                    covers=c.get('covers', True),
                    threads=c.get('threads', DEFAULT_THREADS),
                    rename_preset=c.get('preset', 'flat_artist'),
                    ffmpeg_bin=ffmpeg_bin,
                    fallback_404=c.get('fallback_404', True),
                    spot_quality=fallback_q,
                    pause_event=pause_ev,
                    cancel_event=cancel_ev,
                    on_progress=emit_prog,
                    on_log=emit_log,
                    secondary_token=c.get('tidal_hires_token', ''),
                    extra_urls=c.get('batch_urls'),
                    custom_title=c.get('batch_title', ''),
                    job_row=self.row,
                    track_hints=c.get('track_hints'),
                )
                result_title = res.get('title') or result_title
                failed_items = res.get('failed') or []
                recent = res.get('files') or []
                if res.get('cancelled'):
                    exit_code = 130
                elif failed_items and not recent:
                    exit_code = 1
            elif svc in ('Bandcamp', 'SoundCloud', 'YouTube Music') and not (c.get('spotify_to_tidal') and c.get('tidal_token')):
                try:
                    res = run_ytdlp(url, with_progress=True)
                    result_title = res.get('title') or result_title
                    recent = res.get('files') or []
                    if res.get('cancelled'):
                        exit_code = 130
                except Exception as exc:
                    if cancel_ev.is_set():
                        exit_code = 130
                    else:
                        exit_code = 1
                        emit_log(f'Erro {svc}: {exc}')
            else:
                use_subprocess = True
                if svc in ('Spotify', 'YouTube Music', 'Bandcamp', 'SoundCloud'):
                    try:
                        tracks: list[dict] = []
                        preloaded_tracks = list(c.get('batch_tracks') or [])
                        if c.get('spotify_to_tidal') and c.get('tidal_token'):
                            emit_log(f'💎 Lendo faixas de {svc} para converter para TIDAL FLAC...')
                            if preloaded_tracks:
                                result_title = c.get('batch_title') or result_title
                                tracks = preloaded_tracks
                            else:
                                prev = fetch_playlist_preview(url, spotdl_bin=c.get('program') or executable('spotdl'), ytdlp_bin=executable('yt-dlp'))
                                result_title = prev.get('title') or result_title
                                tracks = prev.get('tracks') or []
                            t_match0 = time.perf_counter()
                            matched_tracks, matched_cnt = match_tracks_to_tidal_flac(
                                tracks, c['tidal_token'], c.get('tidal_cc', 'BR'), cancel_event=cancel_ev
                            )
                            log_perf('MATCH_DONE', matched=matched_cnt, total=len(matched_tracks), ms=int((time.perf_counter() - t_match0) * 1000))
                            if cancel_ev.is_set():
                                exit_code = 130
                                matched_tracks = []
                            else:
                                emit_log(f'💎 {matched_cnt}/{len(matched_tracks)} faixa(s) localizada(s) em FLAC no TIDAL.')
                        elif svc == 'Spotify':
                            if c.get('spotify_to_tidal') and not c.get('tidal_token'):
                                emit_log('ℹ Token TIDAL não conectado — baixando Spotify em HQ padrão.')
                            if preloaded_tracks:
                                result_title = c.get('batch_title') or result_title
                                matched_tracks = preloaded_tracks
                            else:
                                prev = fetch_playlist_preview(url, spotdl_bin=c.get('program') or executable('spotdl'), ytdlp_bin=executable('yt-dlp'))
                                result_title = prev.get('title') or result_title
                                matched_tracks = prev.get('tracks') or []
                        else:
                            matched_tracks = preloaded_tracks

                        if matched_tracks:
                            use_subprocess = False
                            tidal_tracks = [t for t in matched_tracks if str(t.get('url', '')).startswith('https://tidal.com/')]
                            other_tracks = [t for t in matched_tracks if not str(t.get('url', '')).startswith('https://tidal.com/')]
                            tot_all = max(1, len(matched_tracks))
                            done_cnt = 0
                            if tidal_tracks:
                                sub_res = download_tidal_resource_native(
                                    url=tidal_tracks[0]['url'],
                                    token=c['tidal_token'],
                                    user_id=c.get('tidal_uid', ''),
                                    country_code=c.get('tidal_cc', 'BR'),
                                    out_dir=staging_dir,
                                    quality=eff_tidal_q,
                                    covers=c.get('covers', True),
                                    threads=c.get('threads', DEFAULT_THREADS),
                                    rename_preset=c.get('preset', 'flat_artist'),
                                    ffmpeg_bin=ffmpeg_bin,
                                    fallback_404=c.get('fallback_404', True),
                                    spot_quality=fallback_q,
                                    pause_event=pause_ev,
                                    cancel_event=cancel_ev,
                                    on_progress=emit_prog,
                                    on_log=emit_log,
                                    secondary_token=c.get('tidal_hires_token', ''),
                                    extra_urls=[t['url'] for t in tidal_tracks],
                                    custom_title=result_title,
                                )
                                recent.extend(sub_res.get('files') or [])
                                failed_items.extend(sub_res.get('failed') or [])
                                done_cnt += len(tidal_tracks)
                            if other_tracks and not cancel_ev.is_set():
                                emit_log(f'ℹ Baixando {len(other_tracks)} faixa(s) sem equivalente TIDAL em HQ nativa (paralelo)...')
                                from concurrent.futures import ThreadPoolExecutor
                                fallback_lock = threading.Lock()

                                def dl_other_one(t: dict):
                                    nonlocal done_cnt
                                    if cancel_ev.is_set():
                                        return
                                    q_target = t['url'] if svc != 'Spotify' else f'ytsearch1:{t.get("artist", "")} - {t.get("title", "")}'.strip()
                                    disp_t = f'{t.get("artist", "")} - {t.get("title", "")}'.strip(' -')
                                    try:
                                        sub_yt = run_ytdlp(q_target, track_meta=t)
                                        with fallback_lock:
                                            recent.extend(sub_yt.get('files') or [])
                                            failed_items.extend(sub_yt.get('failed') or [])
                                    except Exception as exc:
                                        log_perf('TRACK_ERR', track=f'"{disp_t}"', stage='ytdlp_fallback', err=f'"{str(exc)[:180]}"')
                                        with fallback_lock:
                                            failed_items.append({'url': str(t.get('url') or q_target), 'title': disp_t or q_target, 'error': str(exc)})
                                    with fallback_lock:
                                        done_cnt += 1
                                        emit_prog({
                                            'title': result_title, 'cur': done_cnt, 'total': tot_all,
                                            'pct': int(done_cnt * 100 / tot_all), 'track': disp_t, 'speed': 'HQ',
                                        })

                                max_w = max(1, min(4, len(other_tracks)))
                                pool_yt = ThreadPoolExecutor(max_workers=max_w)
                                try:
                                    list(pool_yt.map(dl_other_one, other_tracks))
                                finally:
                                    pool_yt.shutdown(wait=not cancel_ev.is_set(), cancel_futures=True)
                                if cancel_ev.is_set():
                                    exit_code = 130
                    except Exception as conv_exc:
                        if svc in ('YouTube Music', 'Bandcamp', 'SoundCloud'):
                            use_subprocess = False
                            emit_log(f'ℹ Conversão indisponível ({conv_exc}); usando {svc} HQ...')
                            res_yt = run_ytdlp(url, with_progress=True)
                            recent = res_yt.get('files') or []
                            failed_items = res_yt.get('failed') or []
                            result_title = res_yt.get('title') or result_title
                            exit_code = 130 if cancel_ev.is_set() else (0 if recent or not failed_items else 1)
                        else:
                            emit_log(f'ℹ Pré-leitura Web indisponível ({conv_exc}); usando spotDL HQ...')

                if use_subprocess and not cancel_ev.is_set() and c.get('program') and Path(str(c['program'])).is_file():
                    # spotdl / streamrip hidden subprocess (CREATE_NO_WINDOW)
                    cmd = [c['program'], *c['args']]
                    self.proc = subprocess.Popen(
                        cmd,
                        cwd=str(staging_dir),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        env=c['env'],
                        creationflags=NO_WINDOW,
                    )
                    assert self.proc.stdout is not None
                    for raw_line in iter(self.proc.stdout.readline, b''):
                        if cancel_ev.is_set():
                            self.abort_process_tree()
                            exit_code = 130
                            break
                        line = ANSI.sub('', raw_line.decode('utf-8', 'replace')).strip()
                        if not line:
                            continue
                        emit_log(line)
                        prog = parse_progress_line(line)
                        if prog['pct'] is not None or prog['track'] or prog['speed']:
                            emit_prog({
                                'title': result_title,
                                'cur': prog['item_cur'] or 0,
                                'total': prog['item_tot'] or 0,
                                'pct': prog['pct'],
                                'track': prog['track'],
                                'speed': prog['speed'],
                            })
                    if exit_code == 0:
                        exit_code = self.proc.wait()
                    if cancel_ev.is_set():
                        exit_code = 130
        except Exception as exc:
            exit_code = 1
            emit_log(f'ERRO: {exc}')
            log_perf('JOB_ERR', row=self.row, svc=svc, err=f'"{str(exc)[:180]}"')

        # Post-processing completely off UI thread (skip heavy post-processing on immediate cancel)
        audits = []
        if not cancel_ev.is_set():
            if flat_mode and staging_dir != target_dir and staging_dir.exists():
                moved, embedded_cov = flatten_audio_batch(staging_dir, target_dir)
                recent = moved
                if moved:
                    emit_log(f'  ✓ {len(moved)} faixa(s) pronta(s) em: {target_dir}')
                    if embedded_cov:
                        emit_log(f'  ✓ Capa incorporada em {embedded_cov} arquivo(s).')
            elif not recent and target_dir.exists():
                exts = {'.flac'} if svc in ('TIDAL', 'Qobuz', 'Deezer') else AUDIO_DOWNLOAD_EXTS
                recent = [
                    f for f in target_dir.rglob('*')
                    if f.is_file() and f.suffix.lower() in exts and f.stat().st_mtime >= c['started_at'] - 2
                ]
                for f in recent:
                    repair_flac_container_if_needed(f, ffmpeg_bin=ffmpeg_bin)

            for f in recent:
                if cancel_ev.is_set():
                    break
                if c.get('do_rg'):
                    apply_replaygain(f, ffmpeg_bin=ffmpeg_bin)
                if c.get('do_lrc'):
                    extract_lyrics_to_lrc(f)
            for f in recent[:12]:
                if cancel_ev.is_set():
                    break
                try:
                    audits.append(flac_audit(f))
                except Exception:
                    pass
            if recent and not cancel_ev.is_set() and c.get('tidal_quality') == 'mp3_watch' and svc == 'TIDAL' and ffmpeg_bin:
                mp3_dir = target_dir / '.tmp_mp3_watch'
                mp3s = export_compact_copy(recent, mp3_dir, codec='mp3', bitrate='256k', ffmpeg_bin=ffmpeg_bin)
                if mp3s:
                    final_mp3s: list[Path] = []
                    for m in mp3s:
                        dst_m = target_dir / m.name
                        m.replace(dst_m)
                        final_mp3s.append(dst_m)
                    for orig in recent:
                        if orig.suffix.lower() != '.mp3':
                            orig.unlink(missing_ok=True)
                    shutil.rmtree(mp3_dir, ignore_errors=True)
                    recent = final_mp3s
                    emit_log(f'  ⌚ {len(recent)} faixa(s) convertida(s) para MP3 256k (Huawei Fit 5 / Relógio).')
            if recent and not cancel_ev.is_set() and c.get('do_compact') and ffmpeg_bin:
                comp_dir = target_dir / 'Compacto Opus (Celular)'
                comp = export_compact_copy(recent, comp_dir, codec='opus', bitrate='160k', ffmpeg_bin=ffmpeg_bin)
                if comp:
                    emit_log(f'  ✓ {len(comp)} cópia(s) compacta(s) Opus 160k em: {comp_dir}')
        elif flat_mode and staging_dir != target_dir and staging_dir.exists():
            try:
                moved, _ = flatten_audio_batch(staging_dir, target_dir)
                recent = moved
            except Exception:
                pass

        log_perf('JOB_DONE', row=self.row, svc=svc, exit=exit_code, files=len(recent), failed=len(failed_items), ms=int((time.perf_counter() - t_job0) * 1000))
        payload = {
            'exit_code': exit_code,
            'cancelled': cancel_ev.is_set(),
            'title': result_title,
            'files': recent,
            'failed': failed_items,
            'audits': audits,
            'target_dir': target_dir,
            'svc': svc,
            'url': url,
            'q_label': c.get('q_label', ''),
            'flat_mode': flat_mode,
            'preset': c.get('preset', 'flat_artist'),
            'retry_cnt': c.get('retry_cnt', 0),
        }
        if done_q is not None:
            done_q.put((self.row, payload))
        else:
            self.finished_sig.emit(self.row, payload)


def _tidal_track_id(tr: dict) -> str:
    """Return numeric TIDAL track ID from either tr['id'] or tr['url']."""
    tid = str(tr.get('id') or '').strip()
    if tid:
        return tid
    u = str(tr.get('url') or '').strip()
    if '/track/' in u:
        return u.rstrip('/').split('/')[-1].split('?')[0]
    return ''


class MainWindow(QMainWindow):
    _thumbReady = Signal(str, object)
    _localCoverReady = Signal(int, str, object, str, str, str)
    _trackDetailsReady = Signal(int, object, object)

    def __init__(self):
        super().__init__()
        self.setWindowTitle('Zero Music v1.0 — TIDAL Hi-Fi & Poweramp Edition')
        self.resize(1320, 860)
        self.setMinimumSize(980, 680)
        self.settings = QSettings('LocalDesktop', APP_ID)
        default_base = Path.home() / 'Music' / 'Music Library Manager'
        self.base = Path(self.settings.value('output', str(default_base)))
        try:
            self.base.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        if not self.settings.value('output'):
            self.settings.setValue('output', str(self.base))

        self.queue: list[tuple] = []
        self.active_jobs: dict[int, dict] = {}
        self._cancelling_jobs: dict[int, dict] = {}
        self._finishing_workers: set[QThread] = set()
        self.pause_event = threading.Event()
        self.bg_workers: set[BgWorker] = set()
        self._log_queue: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._progress_queue: queue.SimpleQueue[tuple[int, dict]] = queue.SimpleQueue()
        self._done_queue: queue.SimpleQueue[tuple[int, dict]] = queue.SimpleQueue()
        self.download_cache = DownloadCache(app_data() / 'download_cache.json')
        self.lyrics_cache = LyricsCache(app_data() / 'lyrics_cache')
        self.library_index = LibraryIndex()
        self._lib_view = 'songs'
        self._radio_station: dict | None = None
        self._radio_loading = False
        self.play_history = PlayHistory(app_data() / 'play_history.json')
        self.spotify = SpotifyClient(app_data() / 'spotify_auth.json', str(self.settings.value('spotifyClientId', '') or ''))
        self._home_data: dict = {}
        self._home_loading = False
        self._lib_group_filter: tuple[str, str] = ('', '')
        try:
            self._favorites: set[str] = set(json.loads(str(self.settings.value('favorites', '[]')) or '[]'))
        except (TypeError, ValueError):
            self._favorites = set()
        self._lib_index_running = False
        self._lyrics_key = ''
        self.last_download_dir: Path | None = None
        self.nav_history: list[int] = [TAB_DOWNLOADS]
        self.nav_pos: int = 0
        self.shutting_down = False
        self.scan_rows: list[tuple[str, str, str, str, str, str, str]] = []
        self._lib_scan_sig: tuple | None = None
        self._lib_scan_running: bool = False
        self._lib_scan_gen: int = 0
        self._known_local_cache: list[dict] = []
        self._history_dirty: bool = True
        self._eq_req_id: int = 0
        self._stream_req_id: int = 0
        self._lyrics_req_id: int = 0
        self._lyrics_loaded_track_key: str = ''
        self._last_theme_rgb: tuple[int, int, int] | None = None
        self._last_cover_path: str = ''
        self._last_ui_sec: int = -1
        self._last_sidebar_pl_ts: float = 0.0
        self._last_token_refresh_ts: float = 0.0
        self._last_is_np: bool | None = None
        self._pending_lib_cover_args: tuple[Path, str, str, str] | None = None
        self._pending_lib_cover_timer = QTimer(self)
        self._pending_lib_cover_timer.setSingleShot(True)
        self._pending_lib_cover_timer.setInterval(45)
        self._pending_lib_cover_timer.timeout.connect(self._apply_pending_library_cover)
        self._preview_cache: dict[str, dict] = {}
        self._thumb_cache: dict[str, QPixmap] = {}
        self._thumb_pending: set[str] = set()
        self._thumb_waiters: dict[str, list] = {}
        from concurrent.futures import ThreadPoolExecutor
        self._thumb_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix='mlm_thumb')
        self._thumbReady.connect(self._on_thumb_ready)
        self._local_cover_cache: dict[str, QPixmap] = {}
        self._local_cover_req: int = 0
        self._localCoverReady.connect(self._on_local_cover_ready)
        self._details_req: int = 0
        self._trackDetailsReady.connect(self._on_track_details_ready)
        self._play_source: str = 'library'
        self._shuffle_mode: bool = False
        self._repeat_mode: bool = True
        self._current_play_track: dict = {}
        self._eq_preset: str = 'flat'
        self._track_hints_map: dict[str, dict] = {}

        # Player com dois "decks" (como o Smart Automix do YumaPlayer): durante a transição o deck
        # que sai e o que entra tocam juntos; depois o novo vira self.player.
        self.player, self.audio_output = self._make_deck()
        self._user_volume = 0.85
        self._norm_gain = 1.0
        self._fade_in_factor = 1.0
        self._xfade: dict | None = None
        self._xfade_timer = QTimer(self)
        self._xfade_timer.setInterval(30)
        self._xfade_timer.timeout.connect(self._xfade_tick)
        self.loudness_cache = LoudnessCache(app_data() / 'loudness.json')
        try:
            self._eq_gain_vals = clamp_gains(json.loads(str(self.settings.value('eqGains', '[0,0,0,0,0]'))))
        except (TypeError, ValueError):
            self._eq_gain_vals = clamp_gains([])
        try:
            self._pitch_semis = float(self.settings.value('pitchSemitones', 0) or 0)
        except (TypeError, ValueError):
            self._pitch_semis = 0.0
        try:
            self._playback_rate = float(self.settings.value('playbackRate', 1.0) or 1.0)
        except (TypeError, ValueError):
            self._playback_rate = 1.0
        try:
            self.player.setPlaybackRate(self._playback_rate)
        except Exception:
            pass
        self.sleep_timer = SleepTimer()
        self.stall_guard = StallGuard()
        self._pending_seek_ms = -1
        self._audio_tick = QTimer(self)
        self._audio_tick.setInterval(1000)
        self._audio_tick.timeout.connect(self._on_audio_tick)
        self._audio_tick.start()

        self._build()
        if hasattr(self, 'log'):
            self.log.setMaximumBlockCount(1500)
        self._log_timer = QTimer(self)
        self._log_timer.setInterval(180)
        self._log_timer.timeout.connect(self._drain_log_queue)
        self._log_timer.start()
        self._refresh_deps()
        self.refresh_history()

    @property
    def active(self) -> QProcess | None:
        """Backward-compatible accessor returning first active QProcess or None."""
        for job in self.active_jobs.values():
            return job.get('proc')
        return None

    @active.setter
    def active(self, value: QProcess | None):
        if value is None:
            self.active_jobs.clear()

    def _build(self):
        shell = QWidget()
        shell.setObjectName('shell')
        outer = QVBoxLayout(shell)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(6)
        self._outer_layout = outer
        self._np_active_mode: str = ''

        # Top global TIDAL bar
        topbar = QFrame()
        topbar.setObjectName('topbar')
        topbar.setFixedHeight(52)
        self._topbar_frame = topbar
        tb = QHBoxLayout(topbar)
        tb.setContentsMargins(10, 4, 10, 4)
        tb.setSpacing(8)

        nav_pill = QFrame()
        nav_pill.setObjectName('navpill')
        np_l = QHBoxLayout(nav_pill)
        np_l.setContentsMargins(3, 2, 3, 2)
        np_l.setSpacing(2)
        self.nav_back_btn = ZButton()
        self.nav_back_btn.setObjectName('navpill_btn')
        self.nav_back_btn.setIcon(_make_player_icon('chevron_left', '#d4d4d8', 18))
        self.nav_back_btn.setIconSize(QSize(18, 18))
        self.nav_back_btn.setToolTip('Voltar')
        self.nav_back_btn.clicked.connect(self._nav_back)
        np_l.addWidget(self.nav_back_btn)

        self.nav_fwd_btn = ZButton()
        self.nav_fwd_btn.setObjectName('navpill_btn')
        self.nav_fwd_btn.setIcon(_make_player_icon('chevron_right', '#d4d4d8', 18))
        self.nav_fwd_btn.setIconSize(QSize(18, 18))
        self.nav_fwd_btn.setToolTip('Avançar')
        self.nav_fwd_btn.clicked.connect(self._nav_forward)
        np_l.addWidget(self.nav_fwd_btn)
        tb.addWidget(nav_pill)

        home_btn = ZButton()
        home_btn.setObjectName('navcircle')
        home_btn.setIcon(_make_player_icon('home', '#ffffff', 17))
        home_btn.setIconSize(QSize(17, 17))
        home_btn.setToolTip('Início')
        home_btn.clicked.connect(lambda: self._switch(TAB_HOME))
        tb.addWidget(home_btn)

        self.omni_input = QLineEdit()
        self.omni_input.setObjectName('omnibar')
        self.omni_input.setPlaceholderText('🔍 Busca TIDAL (música/artista) ou cole link TIDAL / Spotify / YT Music para baixar...')
        self.omni_input.returnPressed.connect(self.download_from_omnibar)
        tb.addWidget(self.omni_input, stretch=1)

        omni_dl = ZButton('⬇ Ir / Baixar')
        omni_dl.setObjectName('primary')
        omni_dl.clicked.connect(self.download_from_omnibar)
        _attach_hover_glow(omni_dl, '#D4AF37')
        tb.addWidget(omni_dl)

        quick_folder_btn = ZButton('📁 Pasta')
        quick_folder_btn.setToolTip('Escolher pasta onde os downloads serão salvos')
        quick_folder_btn.clicked.connect(self.pick_download_folder)
        tb.addWidget(quick_folder_btn)

        self.top_status_dot = PulsingStatusDot('#10b981', 12)
        self.top_status_dot.setToolTip('Indicador ao vivo (TIDAL / Downloads / Reprodução)')
        tb.addWidget(self.top_status_dot)

        self.top_tidal_btn = ZButton('🔑 Conectar TIDAL')
        self.top_tidal_btn.setObjectName('chip')
        self.top_tidal_btn.clicked.connect(self.tidal_login)
        tb.addWidget(self.top_tidal_btn)

        cfg_btn = ZButton()
        cfg_btn.setObjectName('navcircle')
        cfg_btn.setIcon(_make_player_icon('settings', '#ffffff', 17))
        cfg_btn.setIconSize(QSize(17, 17))
        cfg_btn.setToolTip('Configurações')
        cfg_btn.clicked.connect(lambda: self._switch(TAB_SETTINGS))
        tb.addWidget(cfg_btn)
        outer.addWidget(topbar)

        # Clean 2-Column TIDAL Desktop Body (Left Sidebar + Panoramic Main Stage)
        body = QHBoxLayout()
        body.setSpacing(6)

        # Left sidebar
        aside = QFrame()
        aside.setObjectName('sidebar')
        aside.setFixedWidth(236)
        self._sidebar_frame = aside
        aside_l = QVBoxLayout(aside)
        aside_l.setContentsMargins(0, 0, 0, 0)
        side_scroll = QScrollArea()
        side_scroll.setWidgetResizable(True)
        side_scroll.setFrameShape(QFrame.NoFrame)
        side_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        side_inner = QWidget()
        side_scroll.setWidget(side_inner)
        aside_l.addWidget(side_scroll)
        side = QVBoxLayout(side_inner)
        self._side_layout = side
        side.setContentsMargins(10, 12, 10, 12)
        side.setSpacing(6)

        lib_head = QHBoxLayout()
        lib_head.setContentsMargins(4, 2, 2, 6)
        brand_mark = QLabel()
        self._side_brand_mark = brand_mark
        brand_mark.setFixedSize(30, 30)
        brand_mark.setPixmap(_make_brand_mark(30))
        lib_head.addWidget(brand_mark)
        title = QLabel('ZERO MUSIC')
        title.setObjectName('brand')
        lib_head.addWidget(title)
        lib_head.addStretch()
        self.side_collapse_btn = ZButton()
        self.side_collapse_btn.setObjectName('navpill_btn')
        self.side_collapse_btn.setIcon(QIcon(_make_line_icon('collapse', '#929292', 18)))
        self.side_collapse_btn.setIconSize(QSize(18, 18))
        self.side_collapse_btn.setToolTip('Recolher / expandir a barra lateral')
        self.side_collapse_btn.clicked.connect(lambda: self._set_sidebar_compact(not getattr(self, '_side_compact', False)))
        lib_head.addWidget(self.side_collapse_btn)
        self._side_brand_title = title
        side.addLayout(lib_head)
        self._side_section_labels: list[QLabel] = []

        self.nav_buttons: list[QPushButton] = []
        self.nav_indices: list[int] = []
        self.nav_views: list[str | None] = []
        nav_sections = [
            ('', [('Início', TAB_HOME, None, 'home'), ('Explorar TIDAL', TAB_EXPLORE, None, 'explore'),
                  ('Rádio', TAB_RADIO, None, 'radio')]),
            ('BIBLIOTECA', [
                ('Músicas', TAB_LIBRARY, 'songs', 'songs'),
                ('Artistas', TAB_LIBRARY, 'artists', 'artists'),
                ('Álbuns', TAB_LIBRARY, 'albums', 'albums'),
                ('Favoritos', TAB_LIBRARY, 'favorites', 'favorites'),
            ]),
            ('DOWNLOADS', [
                ('Baixar && Fila', TAB_DOWNLOADS, None, 'downloads'),
                ('Histórico', TAB_HISTORY, None, 'history'),
            ]),
            ('', [('Configurações', TAB_SETTINGS, None, 'settings')]),
        ]
        for sec_title, items in nav_sections:
            if sec_title:
                hdr = QLabel(sec_title)
                hdr.setObjectName('sectionhdr')
                side.addWidget(hdr)
                self._side_section_labels.append(hdr)
            for label, tab_idx, view, icon_kind in items:
                b = AnimatedNavButton(label, icon_kind=icon_kind)
                b.setToolTip(label.replace('&&', '&'))
                b.setMinimumWidth(1)  # o texto não pode impedir a barra recolhida de ficar estreita
                b.setObjectName('side')
                b.setCheckable(True)
                if view:
                    b.clicked.connect(lambda _=False, v=view: self._open_library_view(v))
                else:
                    b.clicked.connect(lambda _=False, idx=tab_idx: self._switch(idx))
                side.addWidget(b)
                self.nav_buttons.append(b)
                self.nav_indices.append(tab_idx)
                self.nav_views.append(view)

        pl_row = QHBoxLayout()
        pl_hdr = QLabel('PLAYLISTS TIDAL')
        pl_hdr.setObjectName('sectionhdr')
        self._side_section_labels.append(pl_hdr)
        pl_row.addWidget(pl_hdr)
        pl_row.addStretch()
        pl_ref = ZButton('↻')
        self._side_pl_ref = pl_ref
        pl_ref.setObjectName('navcircle')
        pl_ref.setFixedSize(24, 24)
        pl_ref.setToolTip('Atualizar playlists do TIDAL')
        pl_ref.clicked.connect(self._load_sidebar_tidal_playlists)
        pl_row.addWidget(pl_ref)
        side.addLayout(pl_row)

        self.sidebar_playlists_list = QListWidget()
        self.sidebar_playlists_list.setIconSize(QSize(34, 34))
        self.sidebar_playlists_list.itemClicked.connect(self._on_sidebar_playlist_clicked)
        side.addWidget(self.sidebar_playlists_list, stretch=1)

        tip = QFrame()
        tip.setObjectName('card')
        self._side_tip = tip
        tl = QVBoxLayout(tip)
        tl.setContentsMargins(10, 8, 10, 8)
        tl.setSpacing(5)
        self.sidebar_queue_lbl = QLabel(f'Fila vazia • {DEFAULT_THREADS} conexões')
        self.sidebar_queue_lbl.setObjectName('sub')
        self.sidebar_queue_lbl.setWordWrap(True)
        tl.addWidget(self.sidebar_queue_lbl)
        self.right_open_last_btn = ZButton('📂 Abrir Último Download')
        self.right_open_last_btn.setObjectName('chip')
        self.right_open_last_btn.clicked.connect(self.open_last_download_folder)
        tl.addWidget(self.right_open_last_btn)
        side.addWidget(tip)
        body.addWidget(aside)

        # Panoramic main stage (no cramped right panel)
        main_panel = QFrame()
        main_panel.setObjectName('mainstage')
        self._main_panel_frame = main_panel
        main_l = QVBoxLayout(main_panel)
        main_l.setContentsMargins(18, 14, 18, 14)
        self.stack = QStackedWidget()
        main_l.addWidget(self.stack)
        body.addWidget(main_panel, stretch=1)

        # Compatibility stubs for detached right panel widgets
        self.art_cover_lbl = QLabel('♦')
        self.right_track_title = QLabel('Pronto para baixar')
        self.right_track_meta = QLabel('Cole o link da playlist ou música e clique em Baixar.')
        self.right_tidal_detail = QLabel('Verificando sessão TIDAL...')
        self.right_queue_summary = QLabel(f'Fila vazia • {DEFAULT_THREADS} conexões')

        outer.addLayout(body, stretch=1)

        # Bottom TIDAL-inspired player + minimalist vector controls
        bottombar = QFrame()
        bottombar.setObjectName('bottombar')
        bottombar.setFixedHeight(78)
        bb = QHBoxLayout(bottombar)
        bb.setContentsMargins(16, 6, 16, 6)
        bb.setSpacing(16)

        self.bottom_art_thumb = QLabel('♦')
        self.bottom_art_thumb.setFixedSize(48, 48)
        self.bottom_art_thumb.setAlignment(Qt.AlignCenter)
        self.bottom_art_thumb.setCursor(Qt.PointingHandCursor)
        self.bottom_art_thumb.setToolTip('Abrir / Fechar Player em Tela Cheia com Letras')
        self.bottom_art_thumb.mousePressEvent = lambda _e: self._toggle_now_playing_fullscreen()
        self.bottom_art_thumb.setStyleSheet('background:#141418; border:1px solid #24242d; border-radius:6px; color:#D4AF37; font-size:20px;')
        bb.addWidget(self.bottom_art_thumb)

        bl = QVBoxLayout()
        bl.setSpacing(2)
        self.bottom_title = QLabel('Pronto para baixar')
        self.bottom_title.setCursor(Qt.PointingHandCursor)
        self.bottom_title.setToolTip('Abrir Player em Tela Cheia com Letras')
        self.bottom_title.mousePressEvent = lambda _e: self._open_now_playing_mode('lyrics')
        self.bottom_title.setStyleSheet('font-weight:700; font-size:13px; color:#ffffff;')
        self.bottom_sub = QLabel(f'Pasta: {self.base}')
        self.bottom_sub.setCursor(Qt.PointingHandCursor)
        self.bottom_sub.mousePressEvent = lambda _e: self._open_now_playing_mode('lyrics')
        self.bottom_sub.setObjectName('sub')
        bl.addStretch()
        bl.addWidget(self.bottom_title)
        bl.addWidget(self.bottom_sub)
        bl.addStretch()
        bl_wrap = QWidget()
        bl_wrap.setStyleSheet('background: transparent;')
        bl_wrap.setLayout(bl)
        bl_wrap.setMaximumWidth(280)
        bb.addWidget(bl_wrap, stretch=1)

        # Center: Pure TIDAL minimalist white vector transport + full-width thin white seekbar
        bc = QVBoxLayout()
        bc.setSpacing(2)
        bc_btns = QHBoxLayout()
        bc_btns.setAlignment(Qt.AlignCenter)
        bc_btns.setSpacing(18)

        self.bottom_shuffle_btn = ZButton()
        self.bottom_shuffle_btn.setObjectName('player_icon')
        self.bottom_shuffle_btn.setCheckable(True)
        self.bottom_shuffle_btn.setFixedSize(30, 30)
        self.bottom_shuffle_btn.setIcon(_make_player_icon('shuffle', '#929292', 18))
        self.bottom_shuffle_btn.setIconSize(QSize(18, 18))
        self.bottom_shuffle_btn.setToolTip('Modo Aleatório')
        self.bottom_shuffle_btn.toggled.connect(self._set_shuffle_mode)

        b_prev = ZButton()
        b_prev.setObjectName('player_icon')
        b_prev.setFixedSize(30, 30)
        b_prev.setIcon(_make_player_icon('prev', '#ffffff', 18))
        b_prev.setIconSize(QSize(18, 18))
        b_prev.setToolTip('Faixa anterior (tecla Mídia Anterior)')
        b_prev.clicked.connect(self._play_prev_track)

        self.bottom_play_btn = ZButton()
        self.bottom_play_btn.setObjectName('player_play')
        self.bottom_play_btn.setFixedSize(34, 34)
        self.bottom_play_btn.setIcon(_make_player_icon('play', '#ffffff', 22))
        self.bottom_play_btn.setIconSize(QSize(22, 22))
        self.bottom_play_btn.setToolTip('Tocar / Pausar (tecla Play/Pause do teclado)')
        self.bottom_play_btn.clicked.connect(self._toggle_play_pause)

        b_next = ZButton()
        b_next.setObjectName('player_icon')
        b_next.setFixedSize(30, 30)
        b_next.setIcon(_make_player_icon('next', '#ffffff', 18))
        b_next.setIconSize(QSize(18, 18))
        b_next.setToolTip('Próxima faixa (tecla Próxima Mídia)')
        b_next.clicked.connect(self._play_next_track)

        self.bottom_repeat_btn = ZButton()
        self.bottom_repeat_btn.setObjectName('player_icon')
        self.bottom_repeat_btn.setCheckable(True)
        self.bottom_repeat_btn.setChecked(True)
        self.bottom_repeat_btn.setFixedSize(30, 30)
        self.bottom_repeat_btn.setIcon(_make_player_icon('repeat', '#D4AF37', 18))
        self.bottom_repeat_btn.setIconSize(QSize(18, 18))
        self.bottom_repeat_btn.setToolTip('Reprodução contínua')
        self.bottom_repeat_btn.toggled.connect(self._set_repeat_mode)

        bc_btns.addWidget(self.bottom_shuffle_btn)
        bc_btns.addWidget(b_prev)
        bc_btns.addWidget(self.bottom_play_btn)
        bc_btns.addWidget(b_next)
        bc_btns.addWidget(self.bottom_repeat_btn)
        bc.addLayout(bc_btns)

        seek_row = QHBoxLayout()
        seek_row.setSpacing(10)
        self.bottom_time_cur = QLabel('0:00')
        self.bottom_time_cur.setObjectName('sub')
        self.bottom_time_cur.setFixedWidth(36)
        self.bottom_time_cur.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.bottom_seek_slider = QSlider(Qt.Horizontal)
        self.bottom_seek_slider.setObjectName('tidalseek')
        self.bottom_seek_slider.setRange(0, 0)
        self.bottom_seek_slider.setMinimumWidth(400)
        self.bottom_seek_slider.sliderMoved.connect(self._seek)
        self.bottom_time_tot = QLabel('0:00')
        self.bottom_time_tot.setObjectName('sub')
        self.bottom_time_tot.setFixedWidth(36)
        seek_row.addWidget(self.bottom_time_cur)
        seek_row.addWidget(self.bottom_seek_slider, stretch=1)
        seek_row.addWidget(self.bottom_time_tot)
        bc.addLayout(seek_row)
        bb.addLayout(bc, stretch=2)

        # Right: Active Queue Strip (auto-hidden when idle) + Fullscreen/Lyrics + Volume + Quality Pill
        br = QHBoxLayout()
        br.setSpacing(8)
        self.bottom_queue_box = QWidget()
        self.bottom_queue_box.setStyleSheet('background: transparent;')
        bq_l = QHBoxLayout(self.bottom_queue_box)
        bq_l.setContentsMargins(0, 0, 0, 0)
        bq_l.setSpacing(6)
        self.bottom_status_dot = PulsingStatusDot('#D4AF37', 10)
        self.bottom_speed_pill = QLabel(f'{DEFAULT_THREADS} conexões')
        self.bottom_speed_pill.setObjectName('sub')
        self.bottom_progress = QProgressBar()
        self.bottom_progress.setRange(0, 100)
        self.bottom_progress.setValue(0)
        self.bottom_progress.setFixedWidth(84)
        self.bottom_pause_btn = ZButton('⏸')
        self.bottom_pause_btn.setObjectName('chip')
        self.bottom_pause_btn.setToolTip('Pausar / Retomar fila')
        self.bottom_pause_btn.clicked.connect(self.toggle_pause_queue)
        b_cancel = ZButton('✖')
        b_cancel.setObjectName('chip')
        b_cancel.setToolTip('Cancelar fila atual')
        b_cancel.clicked.connect(self.cancel)
        bq_l.addWidget(self.bottom_status_dot)
        bq_l.addWidget(self.bottom_speed_pill)
        bq_l.addWidget(self.bottom_progress)
        bq_l.addWidget(self.bottom_pause_btn)
        bq_l.addWidget(b_cancel)
        self.bottom_queue_box.setVisible(False)
        br.addWidget(self.bottom_queue_box)

        b_np_lyr = ZButton()
        b_np_lyr.setObjectName('player_icon')
        b_np_lyr.setFixedSize(30, 30)
        b_np_lyr.setIcon(_make_player_icon('lyrics', '#d4d4d8', 18))
        b_np_lyr.setIconSize(QSize(18, 18))
        b_np_lyr.setToolTip('Abrir Player Tela Cheia com Letras')
        b_np_lyr.clicked.connect(lambda: self._open_now_playing_mode('lyrics'))

        b_np = ZButton()
        b_np.setObjectName('player_icon')
        b_np.setFixedSize(30, 30)
        b_np.setIcon(_make_player_icon('fullscreen', '#d4d4d8', 18))
        b_np.setIconSize(QSize(18, 18))
        b_np.setToolTip('Tela Cheia do Player')
        b_np.clicked.connect(self._toggle_now_playing_fullscreen)

        vol_lbl = QLabel()
        vol_lbl.setObjectName('sub')
        vol_lbl.setPixmap(_make_player_icon('volume', '#a8a8a8', 18).pixmap(18, 18))
        vol_lbl.setFixedSize(20, 30)
        vol_lbl.setAlignment(Qt.AlignCenter)
        self.bottom_vol_slider = QSlider(Qt.Horizontal)
        self.bottom_vol_slider.setObjectName('tidalseek')
        self.bottom_vol_slider.setRange(0, 100)
        try:
            saved_vol = int(self.settings.value('volume', 85))
        except (TypeError, ValueError):
            saved_vol = 85
        self.bottom_vol_slider.setValue(max(0, min(100, saved_vol)))
        self._user_volume = self.bottom_vol_slider.value() / 100.0
        self._apply_deck_volume()
        self.bottom_vol_slider.setFixedWidth(84)
        self.bottom_vol_slider.setToolTip('Volume')
        self.bottom_vol_slider.valueChanged.connect(self._on_volume_slider)
        self.bottom_quality_pill = QLabel('Hi-Fi Ready')
        self.bottom_quality_pill.setObjectName('pill')
        self.bottom_quality_pill.setFixedHeight(28)
        self.bottom_quality_pill.setAlignment(Qt.AlignCenter)
        self.bottom_audio_btn = ZButton()
        self.bottom_audio_btn.setObjectName('player_icon')
        self.bottom_audio_btn.setFixedSize(30, 30)
        self.bottom_audio_btn.setIcon(_make_player_icon('sliders', '#cfcfcf', 18))
        self.bottom_audio_btn.setIconSize(QSize(18, 18))
        self.bottom_audio_btn.setToolTip('Áudio: equalizador de 5 bandas, tom, velocidade, crossfade e normalização')
        self.bottom_audio_btn.clicked.connect(self.open_audio_settings)
        br.addWidget(self.bottom_audio_btn)
        self.bottom_sleep_btn = ZButton()
        self.bottom_sleep_btn.setObjectName('player_icon')
        self.bottom_sleep_btn.setCheckable(True)
        self.bottom_sleep_btn.setMinimumWidth(30)
        self.bottom_sleep_btn.setFixedHeight(30)
        self.bottom_sleep_btn.setIcon(_make_player_icon('moon', '#cfcfcf', 18))
        self.bottom_sleep_btn.setIconSize(QSize(18, 18))
        self.bottom_sleep_btn.setToolTip('Timer para dormir')
        sleep_menu = QMenu(self.bottom_sleep_btn)
        for txt, mins in (('15 minutos', 15), ('30 minutos', 30), ('45 minutos', 45), ('1 hora', 60), ('1h30', 90),
                          ('Fim da faixa atual', -1), ('Desligar timer', 0)):
            act = sleep_menu.addAction(txt)
            act.triggered.connect(lambda _=False, m=mins: self._set_sleep_timer(m))
        self.bottom_sleep_btn.clicked.connect(lambda: (self._update_sleep_btn(), sleep_menu.exec(
            self.bottom_sleep_btn.mapToGlobal(self.bottom_sleep_btn.rect().topLeft()) - QPointF(0, sleep_menu.sizeHint().height()).toPoint())))
        br.addWidget(self.bottom_sleep_btn)
        self.bottom_fav_btn = ZButton()
        self.bottom_fav_btn.setObjectName('player_icon')
        self.bottom_fav_btn.setCheckable(True)
        self.bottom_fav_btn.setFixedSize(30, 30)
        self.bottom_fav_btn.setIcon(_make_player_icon('heart', '#cfcfcf', 18))
        self.bottom_fav_btn.setIconSize(QSize(18, 18))
        self.bottom_fav_btn.setToolTip('Favoritar a música atual (arquivos locais)')
        self.bottom_fav_btn.clicked.connect(self._toggle_current_favorite)
        br.addWidget(self.bottom_fav_btn)
        self.bottom_mini_btn = ZButton()
        self.bottom_mini_btn.setObjectName('player_icon')
        self.bottom_mini_btn.setFixedSize(30, 30)
        self.bottom_mini_btn.setIcon(_make_player_icon('mini', '#cfcfcf', 18))
        self.bottom_mini_btn.setIconSize(QSize(18, 18))
        self.bottom_mini_btn.setToolTip('Mini player flutuante (Ctrl+M)')
        self.bottom_mini_btn.clicked.connect(self.toggle_mini_player)
        br.addWidget(self.bottom_mini_btn)
        br.addWidget(b_np_lyr)
        br.addWidget(b_np)
        br.addWidget(vol_lbl)
        br.addWidget(self.bottom_vol_slider)
        br.addWidget(self.bottom_quality_pill, alignment=Qt.AlignVCenter)
        bb.addLayout(br)
        outer.addWidget(bottombar)

        self.setCentralWidget(shell)

        self._make_downloads()   # 0 TAB_DOWNLOADS
        self._make_history()     # 1 TAB_HISTORY
        self._make_library()     # 2 TAB_LIBRARY
        self._make_settings()    # 3 TAB_SETTINGS
        self._make_explore()     # 4 TAB_EXPLORE
        self._make_now_playing() # 5 TAB_NOW_PLAYING
        self._make_home()        # 6 TAB_HOME
        self._make_radio()       # 7 TAB_RADIO
        self._apply_responsive_wraps()
        self._wrap_pages_for_small_screens()
        self._switch(TAB_HOME, record=False)
        if str(self.settings.value('sidebarCompact', 'false')) == 'true':
            self._set_sidebar_compact(True)
        QTimer.singleShot(400, lambda: self.refresh_home(force=False))

        self._media_filter = _WindowsMediaKeyFilter(self)
        qa_inst = QApplication.instance()
        if qa_inst is not None:
            qa_inst.installNativeEventFilter(self._media_filter)
        QShortcut(QKeySequence(Qt.Key_MediaPlay), self, activated=self._toggle_play_pause)
        QShortcut(QKeySequence(Qt.Key_MediaTogglePlayPause), self, activated=self._toggle_play_pause)
        QShortcut(QKeySequence(Qt.Key_MediaNext), self, activated=self._play_next_track)
        QShortcut(QKeySequence(Qt.Key_MediaPrevious), self, activated=self._play_prev_track)
        QShortcut(QKeySequence(Qt.Key_F11), self, activated=self._toggle_os_fullscreen)
        QShortcut(QKeySequence('Ctrl+M'), self, activated=self.toggle_mini_player)
        QShortcut(QKeySequence(Qt.Key_Space), self, activated=self._toggle_play_pause_space)
        QShortcut(QKeySequence(Qt.Key_Escape), self, activated=self._on_escape_pressed)
        QShortcut(QKeySequence('Ctrl+K'), self, activated=self._focus_omnibar)
        QShortcut(QKeySequence(Qt.Key_F1), self, activated=self._show_shortcuts)
        QShortcut(QKeySequence('Ctrl+Shift+D'), self, activated=self._toggle_diagnostics)
        # Qualidade de vida: aviso de link copiado, arrastar e soltar links, modo diagnóstico.
        self._link_banner = ui_qol.LinkBanner(self)
        self._link_banner.accepted.connect(self._queue_links_from_banner)
        self._clip_offer = ui_qol.ClipboardOffer()
        self._diag = ui_qol.DiagnosticsOverlay(self)
        self.setAcceptDrops(True)
        if qa_inst is not None:
            qa_inst.applicationStateChanged.connect(self._on_app_state_changed)

    def _focus_omnibar(self):
        self.omni_input.setFocus(Qt.ShortcutFocusReason)
        self.omni_input.selectAll()

    def _show_shortcuts(self):
        rows = ''.join(
            f'<tr><td style="padding:4px 16px 4px 0;color:{C_GOLD}"><b>{k}</b></td><td>{v}</td></tr>'
            for k, v in ui_qol.SHORTCUTS_HELP
        )
        QMessageBox.information(self, 'Atalhos de teclado', f'<table>{rows}</table>')

    def _toggle_diagnostics(self):
        self._diag.toggle()

    def _append_links(self, links):
        existing = self.links.toPlainText().strip()
        new = [u for u in links if u not in existing]
        if new:
            self.links.setPlainText('\n'.join(([existing] if existing else []) + new))
        return new

    def _on_app_state_changed(self, state):
        if state != Qt.ApplicationActive:
            return
        if str(self.settings.value('detectClipboardLinks', 'true')) != 'true':
            return
        try:
            links = self._clip_offer.check(QApplication.clipboard().text(), self.links.toPlainText())
        except Exception:
            return
        if links:
            self._link_banner.offer(
                links, f'Você copiou um {ui_qol.describe_links(links)}. Adicionar à fila de download?'
            )

    def _queue_links_from_banner(self, links):
        self._append_links(links)
        self._switch(TAB_DOWNLOADS)
        self.add_jobs()

    @staticmethod
    def _drop_text(mime):
        text = mime.text() if mime.hasText() else ''
        if mime.hasUrls():
            text += '\n' + '\n'.join(u.toString() for u in mime.urls())
        return text

    def dragEnterEvent(self, e):  # noqa: N802 - Qt API
        if ui_qol.extract_music_links(self._drop_text(e.mimeData())):
            e.acceptProposedAction()
        else:
            super().dragEnterEvent(e)

    def dropEvent(self, e):  # noqa: N802 - Qt API
        links = ui_qol.extract_music_links(self._drop_text(e.mimeData()))
        if not links:
            return super().dropEvent(e)
        e.acceptProposedAction()
        new = self._append_links(links)
        self._switch(TAB_DOWNLOADS)
        n = len(new)
        msg = (f'{n} link(s) adicionados à caixa de download. Clique em "Adicionar à Fila e Baixar".'
               if n else 'Esses links já estavam na caixa de download.')
        self._link_banner.offer([], msg, timeout_ms=7000)

    def resizeEvent(self, e):  # noqa: N802 - Qt API
        super().resizeEvent(e)
        banner = getattr(self, '_link_banner', None)
        if banner is not None and banner.isVisible():
            banner.reposition()

    def _apply_responsive_wraps(self):
        # Textos longos não podem ditar a largura mínima da janela (1280x720 precisa caber).
        # minimumWidth(0) não tem efeito no Qt (0 = "use o minimumSizeHint"), por isso 1 px:
        # o layout continua dando ao texto a largura preferida quando há espaço.
        for lbl in self.findChildren(QLabel):
            if lbl.objectName() in ('pill', 'pillwarn', 'coverthumb', 'brand', 'headline') or isinstance(lbl, AnimatedCoverLabel) \
                    or lbl is getattr(self, 'np_badge_lbl', None):
                continue
            if len(lbl.text()) > 12 or lbl in (getattr(self, 'bottom_title', None), getattr(self, 'bottom_sub', None)):
                lbl.setMinimumWidth(1)
            par = lbl.parentWidget()
            par_ly = par.layout() if par else None
            if lbl.objectName() in ('headline', 'brand') or lbl is getattr(self, 'np_badge_lbl', None):
                continue
            if self.stack.isAncestorOf(lbl) and (isinstance(par_ly, QVBoxLayout) or len(lbl.text()) > 48):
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
            if frm.objectName() in ('pill', 'pillwarn', 'coverthumb') or isinstance(frm, QLabel):
                continue
            frm.setMinimumWidth(0)

    def _wrap_pages_for_small_screens(self):
        """Cada tela fica dentro de uma área rolável: em 1280x720 nada é cortado nem sobreposto;
        em telas maiores a página ocupa tudo e as barras de rolagem não aparecem."""
        for i in range(self.stack.count()):
            page = self.stack.widget(i)
            if isinstance(page, QScrollArea):
                continue
            self.stack.removeWidget(page)
            sa = QScrollArea()
            sa.setObjectName('pagescroll')
            sa.setWidgetResizable(True)
            sa.setFrameShape(QFrame.NoFrame)
            sa.setWidget(page)
            self.stack.insertWidget(i, sa)

    def _current_track_key(self) -> str:
        cur = self._current_play_track or {}
        if not cur:
            return ''
        return f"{cur.get('orig_path') or cur.get('path') or cur.get('url') or ''}|{cur.get('title') or ''}"

    def _animate_widget_reveal(self, widget: QWidget | None, duration: int = 155, force: bool = False):
        if widget is None or self.shutting_down or not force or ui_motion.reduced_motion():
            return
        duration = ui_motion.duration(duration)
        prev = getattr(self, '_active_reveal_anim', None)
        if prev is not None:
            try:
                prev.stop()
            except RuntimeError:
                pass
        prev_target = getattr(self, '_active_reveal_target', None)
        if prev_target is not None and prev_target is not widget:
            try:
                prev_target.setGraphicsEffect(None)
            except RuntimeError:
                pass
        eff = QGraphicsOpacityEffect(widget)
        eff.setOpacity(0.72)
        widget.setGraphicsEffect(eff)
        anim = QPropertyAnimation(eff, b'opacity', widget)
        anim.setDuration(max(60, duration))
        anim.setStartValue(0.72)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.OutCubic)

        def cleanup(w=widget, a=anim):
            if getattr(self, '_active_reveal_anim', None) is a:
                self._active_reveal_anim = None
                self._active_reveal_target = None
            try:
                if w.graphicsEffect() is eff:
                    w.setGraphicsEffect(None)
            except RuntimeError:
                pass

        anim.finished.connect(cleanup)
        self._active_reveal_anim = anim
        self._active_reveal_target = widget
        anim.start()

    def _slide_in(self, w: QWidget | None):
        """Transição leve: a tela sobe 16 px e assenta (sem efeitos gráficos caros)."""
        if w is None or QApplication.platformName() == 'offscreen' or str(self.settings.value('animations', 'true')) != 'true' or ui_motion.reduced_motion():
            return
        end = w.pos()
        anim = QPropertyAnimation(w, b'pos', w)
        anim.setDuration(ui_motion.duration(210))
        anim.setStartValue(end + QPointF(0, 16).toPoint())
        anim.setEndValue(end)
        anim.setEasingCurve(QEasingCurve.OutCubic)
        self._page_anim = anim
        anim.start()

    def _switch(self, idx: int, record: bool = True):
        t0 = time.perf_counter()
        if idx < 0 or idx >= self.stack.count():
            return
        changed = (self.stack.currentIndex() != idx)
        self.stack.setCurrentIndex(idx)
        cur_view = getattr(self, '_lib_view', 'songs')
        for btn, tab_idx, view in zip(self.nav_buttons, self.nav_indices, getattr(self, 'nav_views', [None] * len(self.nav_buttons))):
            btn.setChecked(tab_idx == idx and (view is None or view == cur_view))
        is_np = (idx == TAB_NOW_PLAYING)
        if getattr(self, '_last_is_np', None) != is_np:
            self._last_is_np = is_np
            if hasattr(self, '_topbar_frame'):
                self._topbar_frame.setVisible(not is_np)
            if hasattr(self, '_sidebar_frame'):
                self._sidebar_frame.setVisible(not is_np)
            if hasattr(self, '_outer_layout'):
                self._outer_layout.setContentsMargins(0 if is_np else 8, 0 if is_np else 8, 0 if is_np else 8, 0)
            if hasattr(self, '_main_panel_frame') and self._main_panel_frame.layout():
                self._main_panel_frame.layout().setContentsMargins(0 if is_np else 18, 0 if is_np else 14, 0 if is_np else 18, 0 if is_np else 14)
        if record and (not self.nav_history or self.nav_history[self.nav_pos] != idx):
            self.nav_history = self.nav_history[: self.nav_pos + 1]
            self.nav_history.append(idx)
            self.nav_pos = len(self.nav_history) - 1
        self._update_nav_buttons()
        if idx == TAB_HISTORY:
            if getattr(self, '_history_dirty', True):
                self.refresh_history()
        elif idx == TAB_LIBRARY:
            self._refresh_library_folder_combo()
            self.scan_library(force=False)
        elif idx == TAB_HOME and changed:
            self.refresh_home(force=False)
        elif idx == TAB_RADIO and changed:
            self.refresh_radio()
        elif idx == TAB_NOW_PLAYING:
            cur_key = self._current_track_key()
            if not self._np_active_mode:
                self._np_active_mode = 'lyrics'
                if hasattr(self, 'np_drawer'):
                    self.np_drawer.setVisible(True)
                self._sync_np_tab_checks()
                if cur_key:
                    self._load_np_content('lyrics')
            elif hasattr(self, 'np_drawer') and not self.np_drawer.isHidden() and cur_key and cur_key != getattr(self, '_lyrics_loaded_track_key', ''):
                self._load_np_content(self._np_active_mode)
        if changed:
            self._animate_widget_reveal(self.stack.currentWidget(), duration=150)
            self._slide_in(self.stack.currentWidget())
        log_perf('UI_SWITCH', tab=idx, ms=int((time.perf_counter() - t0) * 1000))

    def _toggle_now_playing_fullscreen(self):
        if self.stack.currentIndex() == TAB_NOW_PLAYING:
            if self.nav_pos > 0:
                self._nav_back()
            else:
                self._switch(TAB_LIBRARY)
        else:
            self._open_now_playing_mode(self._np_active_mode or 'lyrics')

    def _open_now_playing_mode(self, mode: str):
        desired = mode or 'lyrics'
        if self.stack.currentIndex() != TAB_NOW_PLAYING:
            if not self._np_active_mode:
                self._np_active_mode = desired
            self._switch(TAB_NOW_PLAYING)
        if hasattr(self, 'np_drawer'):
            cur_key = self._current_track_key()
            if self.np_drawer.isHidden() or self._np_active_mode != desired:
                self._open_np_drawer(desired)
            elif cur_key and cur_key != getattr(self, '_lyrics_loaded_track_key', ''):
                self._load_np_content(desired)

    def _update_nav_buttons(self):
        can_b = self.nav_pos > 0
        can_f = self.nav_pos < len(self.nav_history) - 1
        self.nav_back_btn.setEnabled(can_b)
        self.nav_fwd_btn.setEnabled(can_f)
        self.nav_back_btn.setIcon(_make_player_icon('chevron_left', '#ffffff' if can_b else '#52525b', 18))
        self.nav_fwd_btn.setIcon(_make_player_icon('chevron_right', '#ffffff' if can_f else '#52525b', 18))

    def _nav_back(self):
        if self.nav_pos > 0:
            self.nav_pos -= 1
            self._switch(self.nav_history[self.nav_pos], record=False)

    def _nav_forward(self):
        if self.nav_pos < len(self.nav_history) - 1:
            self.nav_pos += 1
            self._switch(self.nav_history[self.nav_pos], record=False)

    @staticmethod
    def _card(layout: QVBoxLayout):
        card = QFrame()
        card.setObjectName('card')
        inside = QVBoxLayout(card)
        inside.setContentsMargins(14, 12, 14, 12)
        inside.setSpacing(9)
        layout.addWidget(card)
        return inside

    def _make_downloads(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 8, 8)
        layout.setSpacing(11)

        # Green Hero + Folder quick selector
        hero = QFrame()
        hero.setObjectName('hero')
        hl = QVBoxLayout(hero)
        hl.setContentsMargins(16, 14, 16, 14)
        hl.setSpacing(8)

        h_top = QHBoxLayout()
        h_title = QLabel('Baixar músicas & playlists (TIDAL FLAC • Spotify HQ)')
        h_title.setStyleSheet('font-size:17px; font-weight:800;')
        h_title.setWordWrap(True)
        h_top.addWidget(h_title, stretch=1)
        self.dl_tidal_label = QLabel('TIDAL: verificando...')
        self.dl_tidal_label.setObjectName('pill')
        h_top.addWidget(self.dl_tidal_label)
        hl.addLayout(h_top)

        self.dl_folder_label = QLabel(f'Pasta de destino: {self.base}')
        self.dl_folder_label.setStyleSheet('color:#d8f5e3; font-size:12px;')
        self.dl_folder_label.setWordWrap(True)
        hl.addWidget(self.dl_folder_label)

        folder_row = QHBoxLayout()
        pick_btn = ZButton('Escolher Pasta...')
        pick_btn.clicked.connect(self.pick_download_folder)
        folder_row.addWidget(pick_btn)
        open_btn = ZButton('Abrir Pasta')
        open_btn.clicked.connect(self.open_folder)
        folder_row.addWidget(open_btn)
        self.open_last_btn = ZButton('Último DOWNLOAD FEITO')
        self.open_last_btn.setEnabled(False)
        self.open_last_btn.clicked.connect(self.open_last_download_folder)
        folder_row.addWidget(self.open_last_btn)
        logs_btn = ZButton('📋 Abrir Logs')
        logs_btn.setToolTip('Abrir pasta com logs de desempenho (performance.log) e erros (crash.log)')
        logs_btn.clicked.connect(self.open_logs_folder)
        folder_row.addWidget(logs_btn)
        folder_row.addStretch()
        hl.addLayout(folder_row)
        layout.addWidget(hero)

        # Queue Input + Quality Selector right before adding to queue
        c = self._card(layout)
        c.addWidget(QLabel('<b>Cole um ou mais links por linha (playlist, álbum ou música):</b>'))
        self.links = QPlainTextEdit()
        self.links.setPlaceholderText(
            'https://tidal.com/playlist/...\n'
            'https://open.spotify.com/playlist/...\n'
            'https://music.youtube.com/playlist?list=...  |  https://artista.bandcamp.com/album/...'
        )
        self.links.setFixedHeight(76)
        c.addWidget(self.links)

        q_grid = QGridLayout()
        q_grid.setSpacing(8)
        q_grid.addWidget(QLabel('Qualidade TIDAL (FLAC):'), 0, 0)
        self.quality = ZComboBox()
        self.quality.addItem('FLAC Máxima Hi-Res: até 24-bit / 192 kHz (MAX)', 'max')
        self.quality.addItem('FLAC CD Lossless: 16-bit / 44,1 kHz (HIGH)', 'high')
        self.quality.addItem('AAC Alta Qualidade: 320 kbps (NORMAL)', 'normal')
        self.quality.addItem('⌚ MP3 Relógio / Universal (256 kbps • Huawei Fit 5)', 'mp3_watch')
        self.quality.setCurrentIndex(int(self.settings.value('qualityIndex', 0)))
        self.quality.currentIndexChanged.connect(lambda: self.settings.setValue('qualityIndex', self.quality.currentIndex()))
        q_grid.addWidget(self.quality, 0, 1)

        q_grid.addWidget(QLabel('Qualidade Spotify / Web:'), 1, 0)
        self.spotify_quality = ZComboBox()
        for key, (_, _, label) in SPOTIFY_QUALITIES.items():
            self.spotify_quality.addItem(label, key)
        saved_spot = str(self.settings.value('spotifyQuality', 'm4a_raw'))
        self.spotify_quality.setCurrentIndex(max(0, self.spotify_quality.findData(saved_spot)))
        self.spotify_quality.currentIndexChanged.connect(lambda: self.settings.setValue('spotifyQuality', self.spotify_quality.currentData()))
        q_grid.addWidget(self.spotify_quality, 1, 1)

        q_grid.addWidget(QLabel('Velocidade & Paralelo:'), 2, 0)
        speed_policy_row = QHBoxLayout()
        self.download_threads = ZComboBox()
        self.download_threads.addItem('8 conexões', 8)
        self.download_threads.addItem('12 conexões', 12)
        self.download_threads.addItem('4 conexões', 4)
        saved_threads = int(self.settings.value('downloadThreads', DEFAULT_THREADS))
        self.download_threads.setCurrentIndex(max(0, self.download_threads.findData(saved_threads)))
        self.download_threads.currentIndexChanged.connect(lambda: self.settings.setValue('downloadThreads', self.download_threads.currentData()))
        speed_policy_row.addWidget(self.download_threads)

        self.concurrent_combo = ZComboBox()
        for n in (1, 2, 3, 4):
            self.concurrent_combo.addItem(f'{n} paralelo(s)', n)
        saved_conc = int(self.settings.value('maxConcurrentJobs', 1))
        self.concurrent_combo.setCurrentIndex(max(0, self.concurrent_combo.findData(saved_conc)))
        self.concurrent_combo.currentIndexChanged.connect(lambda: self.settings.setValue('maxConcurrentJobs', self.concurrent_combo.currentData()))
        speed_policy_row.addWidget(self.concurrent_combo, stretch=1)
        q_grid.addLayout(speed_policy_row, 2, 1)

        q_grid.addWidget(QLabel('Modo de qualidade:'), 3, 0)
        self.download_policy = ZComboBox()
        self.download_policy.addItem('Automático (FLAC + HQ)', 'auto')
        self.download_policy.addItem('Somente FLAC', 'flac')
        self.download_policy.setCurrentIndex(max(0, self.download_policy.findData(str(self.settings.value('downloadPolicy', 'auto')))))
        self.download_policy.currentIndexChanged.connect(lambda: self.settings.setValue('downloadPolicy', self.download_policy.currentData()))
        q_grid.addWidget(self.download_policy, 3, 1)

        q_grid.addWidget(QLabel('Nome dos arquivos:'), 4, 0)
        self.rename_preset_combo = ZComboBox()
        for key, label in RENAME_PRESETS.items():
            self.rename_preset_combo.addItem(label, key)
        saved_preset = str(self.settings.value('renamePreset', 'flat_artist'))
        self.rename_preset_combo.setCurrentIndex(max(0, self.rename_preset_combo.findData(saved_preset)))
        self.rename_preset_combo.currentIndexChanged.connect(lambda: self.settings.setValue('renamePreset', self.rename_preset_combo.currentData()))
        q_grid.addWidget(self.rename_preset_combo, 4, 1)
        c.addLayout(q_grid)

        self.flat_download_chk = ZCheckBox('Pasta única p/ celular (DOWNLOAD FEITO data/hora)')
        self.flat_download_chk.setToolTip('Salva todas as músicas soltas em uma única pasta DOWNLOAD FEITO DD-MM-AAAA HH-MM-SS com capa e metadados.')
        self.flat_download_chk.setChecked(self.settings.value('flatDownloadFolder', 'true') == 'true')
        self.flat_download_chk.toggled.connect(lambda ch: self.settings.setValue('flatDownloadFolder', 'true' if ch else 'false'))
        c.addWidget(self.flat_download_chk)

        self.skip_existing_chk = ZCheckBox('Retomar sem duplicar (pular já baixadas)')
        self.skip_existing_chk.setChecked(self.settings.value('skipDuplicates', 'true') == 'true')
        self.skip_existing_chk.toggled.connect(lambda ch: self.settings.setValue('skipDuplicates', 'true' if ch else 'false'))
        c.addWidget(self.skip_existing_chk)

        self.fallback_404_chk = ZCheckBox('Se faixa TIDAL der 404, buscar alternativa em Alta Qualidade')
        self.fallback_404_chk.setChecked(self.settings.value('fallback404', 'true') == 'true')
        self.fallback_404_chk.toggled.connect(lambda ch: self.settings.setValue('fallback404', 'true' if ch else 'false'))
        c.addWidget(self.fallback_404_chk)

        self.spotify_to_tidal_chk = ZCheckBox('💎 Converter Spotify → TIDAL FLAC (ISRC) automaticamente (requer Token TIDAL)')
        self.spotify_to_tidal_chk.setToolTip(
            'Lê as faixas da playlist Spotify e busca o equivalente lossless no TIDAL (requer assinatura/Token TIDAL ativo).'
        )
        self.spotify_to_tidal_chk.setChecked(self.settings.value('spotifyToTidalFlac', 'false') == 'true')
        self.spotify_to_tidal_chk.toggled.connect(lambda ch: self.settings.setValue('spotifyToTidalFlac', 'true' if ch else 'false'))
        c.addWidget(self.spotify_to_tidal_chk)

        self.suggest_similar_chk = ZCheckBox('✨ Sugerir músicas e artistas parecidos (curadoria TIDAL) antes de baixar')
        self.suggest_similar_chk.setChecked(self.settings.value('suggestSimilarTracks', 'true') == 'true')
        self.suggest_similar_chk.toggled.connect(lambda ch: self.settings.setValue('suggestSimilarTracks', 'true' if ch else 'false'))
        c.addWidget(self.suggest_similar_chk)

        opt_row = QHBoxLayout()
        self.preview_btn = ZButton('🔍 Ver Faixas / Selecionar')
        self.preview_btn.clicked.connect(self.open_playlist_preview)
        opt_row.addWidget(self.preview_btn)
        opt_row.addStretch()
        self.download_btn = ZButton('⬇ Adicionar à Fila e Baixar')
        self.download_btn.setObjectName('primary')
        self.download_btn.clicked.connect(self.add_jobs)
        opt_row.addWidget(self.download_btn)
        c.addLayout(opt_row)

        # Live Queue + Log
        q = self._card(layout)
        hdr = QHBoxLayout()
        hdr.addWidget(QLabel('<b>Fila de downloads ao vivo</b>'))
        hdr.addStretch()
        self.pause_btn = ZButton('⏸ Pausar Fila')
        self.pause_btn.clicked.connect(self.toggle_pause_queue)
        hdr.addWidget(self.pause_btn)
        self.cancel_btn = ZButton('✖ Cancelar Agora')
        self.cancel_btn.clicked.connect(self.cancel)
        hdr.addWidget(self.cancel_btn)
        self.clear_queue_btn = ZButton('🗑 Limpar Fila')
        self.clear_queue_btn.clicked.connect(self.clear_queue_table)
        hdr.addWidget(self.clear_queue_btn)
        q.addLayout(hdr)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(['Origem', 'Música / Playlist', 'Qualidade', 'Status'])
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.table.setMinimumHeight(130)
        q.addWidget(self.table)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        q.addWidget(self.progress)

        q.addWidget(QLabel('Registro das operações'))
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(800)
        self.log.setFixedHeight(110)
        q.addWidget(self.log)

        scroll.setWidget(page)
        self.stack.addWidget(scroll)

    def _make_history(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        top = QHBoxLayout()
        title = QLabel('Histórico de Downloads')
        title.setObjectName('headline')
        top.addWidget(title)
        top.addStretch()
        b_open = ZButton('Abrir Pasta')
        b_open.setObjectName('primary')
        b_open.clicked.connect(self._open_selected_history_folder)
        top.addWidget(b_open)
        b_view = ZButton('Ver Músicas')
        b_view.clicked.connect(self._view_selected_history_tracks)
        top.addWidget(b_view)
        b_retry = ZButton('↻ Rebaixar Falhas')
        b_retry.clicked.connect(self._retry_selected_history_failures)
        top.addWidget(b_retry)
        b_clear = ZButton('Limpar')
        b_clear.clicked.connect(self._clear_history_clicked)
        top.addWidget(b_clear)
        layout.addLayout(top)

        filt = QHBoxLayout()
        self.hist_search = QLineEdit()
        self.hist_search.setPlaceholderText('Filtrar por música, playlist, origem ou pasta...')
        self.hist_search.textChanged.connect(self._apply_history_filter)
        filt.addWidget(self.hist_search, stretch=1)
        self.hist_status_filter = ZComboBox()
        self.hist_status_filter.addItems(['Todos', 'Concluído', 'Parcial / Falha'])
        self.hist_status_filter.currentIndexChanged.connect(self._apply_history_filter)
        filt.addWidget(self.hist_status_filter)
        layout.addLayout(filt)

        self.history_table = QTableWidget(0, 7)
        self.history_table.setHorizontalHeaderLabels(['Data / Hora', 'Origem', 'Música / Playlist', 'Pasta', 'Faixas', 'Qualidade', 'Status'])
        self.history_table.verticalHeader().setVisible(False)
        self.history_table.setAlternatingRowColors(True)
        self.history_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.history_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.history_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.history_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.history_table.doubleClicked.connect(lambda: self._view_selected_history_tracks())
        layout.addWidget(self.history_table, stretch=1)

        self.history_note = QLabel('Dê duplo clique em um item do histórico para abrir as músicas baixadas.')
        self.history_note.setObjectName('sub')
        layout.addWidget(self.history_note)
        self.stack.addWidget(page)

    def _make_library(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        top = QHBoxLayout()
        title = QLabel('Músicas • Poweramp')
        title.setObjectName('headline')
        top.addWidget(title)
        top.addStretch()
        self.lib_folder_combo = ZComboBox()
        self.lib_folder_combo.currentIndexChanged.connect(lambda _i: self.scan_library(force=True))
        top.addWidget(self.lib_folder_combo, stretch=1)
        scan = ZButton('↻ Atualizar')
        scan.setObjectName('primary')
        scan.clicked.connect(lambda: self.scan_library(force=True))
        top.addWidget(scan)
        layout.addLayout(top)

        act_bar = FlowLayout(spacing=6)
        b_spec = ZButton('🔬 FLAC Falso')
        b_spec.setObjectName('chip')
        b_spec.clicked.connect(self.run_spectral_audit)
        b_comp = ZButton('📱 Opus 160k')
        b_comp.setObjectName('chip')
        b_comp.clicked.connect(self.export_compact_for_phone)
        b_watch = ZButton('⌚ Relógio (MP3)')
        b_watch.setObjectName('chip')
        b_watch.setToolTip('Converter faixas para MP3 256 kbps compatível com Huawei Watch Fit 5 e qualquer aparelho')
        b_watch.clicked.connect(self.export_watch_mp3)
        b_send = ZButton('📲 Enviar S25/MTP')
        b_send.setObjectName('chip')
        b_send.clicked.connect(self.send_to_phone_or_usb)
        b_m3u8 = ZButton('📤 .m3u8 Poweramp')
        b_m3u8.setObjectName('chip')
        b_m3u8.setToolTip('Exportar playlist .m3u8 desta pasta para abrir no Poweramp Android')
        b_m3u8.clicked.connect(self._export_library_m3u8)
        b_open = ZButton('📂 Pasta')
        b_open.setObjectName('chip')
        b_open.clicked.connect(self._open_library_selected_folder)
        b_health = ZButton('🧹 Verificar Biblioteca')
        b_health.setObjectName('chip')
        b_health.setToolTip('Procura duplicatas (respeitando remix/live/acoustic), arquivos incompletos ou corrompidos '
                            'e registros órfãos. Nada é apagado: os arquivos só são movidos para revisão se você confirmar.')
        b_health.clicked.connect(self.run_library_health_check)
        self.lib_health_btn = b_health
        self.lib_eq_combo = ZComboBox()
        self.lib_eq_combo.setToolTip('Preset Equalizador Poweramp (FFmpeg lossless)')
        for eq_k, (eq_lbl, _af) in EQ_PRESETS.items():
            self.lib_eq_combo.addItem(f'🎛 EQ: {eq_lbl}', eq_k)
        self.lib_eq_combo.currentIndexChanged.connect(lambda _i: self._set_eq_preset(str(self.lib_eq_combo.currentData() or 'flat')))
        b_meta = ZButton('🏷 Recuperar Metadados')
        b_meta.setObjectName('chip')
        b_meta.setToolTip('Completa título, artista, álbum, ano, ISRC e capa das músicas já baixadas sem baixar de novo. '
                          'Usa as tags existentes, o nome do arquivo e o MusicBrainz (ISRC primeiro). Só preenche o que falta.')
        b_meta.clicked.connect(self.run_metadata_recovery)
        self.lib_meta_btn = b_meta
        for btn in (b_spec, b_comp, b_watch, b_send, b_m3u8, b_open, b_health, b_meta):
            act_bar.addWidget(btn)
        act_bar.addWidget(self.lib_eq_combo)
        act_bar.addStretch()
        layout.addLayout(act_bar)

        self.lib_art_banner = QFrame()
        self.lib_art_banner.setObjectName('card')
        self.lib_art_banner.setFixedHeight(108)
        self.lib_art_banner.setStyleSheet('QFrame#card { background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #1c170b, stop:1 #0b0b0f); border:1px solid #3a2f12; border-radius:12px; }')
        bl = QHBoxLayout(self.lib_art_banner)
        bl.setContentsMargins(12, 10, 14, 10)
        bl.setSpacing(14)
        self.lib_banner_cover = AnimatedCoverLabel('♫')
        self.lib_banner_cover.setObjectName('coverthumb')
        self.lib_banner_cover.setFixedSize(82, 82)
        self.lib_banner_cover.setAlignment(Qt.AlignCenter)
        self.lib_banner_cover.setCursor(Qt.PointingHandCursor)
        self.lib_banner_cover.mousePressEvent = lambda _e: self._open_now_playing_mode('lyrics')
        self.lib_banner_cover.setStyleSheet('background:#141419; border:1px solid #262630; border-radius:8px; color:#D4AF37; font-size:28px;')
        bl.addWidget(self.lib_banner_cover)
        bt = QVBoxLayout()
        bt.setSpacing(4)
        self.lib_banner_title = QLabel('Selecione uma música para ver capa e detalhes')
        self.lib_banner_title.setStyleSheet('font-size:15px; font-weight:800; color:#ffffff;')
        self.lib_banner_sub = QLabel('Poweramp Dark Hi-Res Skin • Duplo clique para tocar')
        self.lib_banner_sub.setObjectName('sub')
        self.lib_waveform = PowerampWaveformBar('poweramp-library')
        self.lib_waveform.setFixedHeight(28)
        self.lib_waveform.seekRequested.connect(self._seek)
        bt.addWidget(self.lib_banner_title)
        bt.addWidget(self.lib_banner_sub)
        bt.addWidget(self.lib_waveform)
        bl.addLayout(bt, stretch=1)
        b_full = ZButton('⛶ Tela Cheia')
        b_full.setObjectName('primary')
        _attach_hover_glow(b_full, '#D4AF37')
        b_full.clicked.connect(lambda: self._open_now_playing_mode('lyrics'))
        bl.addWidget(b_full)
        layout.addWidget(self.lib_art_banner)

        self.lib_summary = QLabel('Selecione uma pasta ou clique em Atualizar para auditar formato, bits/kHz, espectro e capas.')
        self.lib_summary.setObjectName('sub')
        layout.addWidget(self.lib_summary)

        view_row = QHBoxLayout()
        view_row.setSpacing(6)
        self.lib_view_btns: dict[str, QPushButton] = {}
        for key, label in (('songs', 'Músicas'), ('artists', 'Artistas'), ('albums', 'Álbuns'), ('favorites', '♥ Favoritos')):
            vb = ZButton(label)
            vb.setObjectName('chip')
            vb.setCheckable(True)
            vb.clicked.connect(lambda _=False, k=key: self._open_library_view(k))
            view_row.addWidget(vb)
            self.lib_view_btns[key] = vb
        self.lib_filter_chip = ZButton('')
        self.lib_filter_chip.setObjectName('chip')
        self.lib_filter_chip.setToolTip('Remover filtro')
        self.lib_filter_chip.setVisible(False)
        self.lib_filter_chip.clicked.connect(lambda: self._set_library_group_filter('', ''))
        view_row.addWidget(self.lib_filter_chip)
        view_row.addStretch()
        self.lib_search = QLineEdit()
        self.lib_search.setPlaceholderText('Buscar na biblioteca: música, artista, formato...')
        self.lib_search.setClearButtonEnabled(True)
        self.lib_search.setMinimumWidth(260)
        self._lib_search_timer = QTimer(self)
        self._lib_search_timer.setSingleShot(True)
        self._lib_search_timer.setInterval(120)
        self._lib_search_timer.timeout.connect(self._apply_library_filters)
        self.lib_search.textChanged.connect(lambda _t: self._lib_search_timer.start())
        view_row.addWidget(self.lib_search)
        layout.addLayout(view_row)

        lib_body = QHBoxLayout()
        lib_body.setSpacing(12)
        lib_left = QVBoxLayout()
        lib_left.setSpacing(0)
        lib_body.addLayout(lib_left, stretch=1)
        lib_body.addWidget(self._build_track_details_panel())
        layout.addLayout(lib_body, stretch=1)

        self.lib_group_list = QListWidget()
        self.lib_group_list.setVisible(False)
        self.lib_group_list.setIconSize(QSize(34, 34))
        self.lib_group_list.itemClicked.connect(self._on_library_group_clicked)
        lib_left.addWidget(self.lib_group_list, stretch=1)

        self.lib_table = QTableWidget(0, 7)
        self.lib_table.setHorizontalHeaderLabels(['Título', 'Artista', 'Formato', 'Qualidade Real', 'Espectro', 'Capa', 'Tamanho'])
        self.lib_table.verticalHeader().setVisible(False)
        self.lib_table.verticalHeader().setDefaultSectionSize(44)
        self.lib_table.setShowGrid(False)
        self.lib_table.setIconSize(QSize(34, 34))
        self.lib_table.setAlternatingRowColors(True)
        self.lib_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.lib_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.lib_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.lib_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.lib_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.lib_table.itemSelectionChanged.connect(self._on_library_selection_changed)
        self.lib_table.doubleClicked.connect(self._play_selected_track)
        lib_left.addWidget(self.lib_table, stretch=1)

        # Integrated Mini Player
        pcard = QFrame()
        pcard.setObjectName('card')
        pl = QHBoxLayout(pcard)
        pl.setContentsMargins(10, 8, 10, 8)
        pl.setSpacing(8)
        self.play_btn = ZButton('▶')
        self.play_btn.setObjectName('primary')
        self.play_btn.setFixedWidth(40)
        self.play_btn.clicked.connect(self._toggle_play_pause)
        stop_btn = ZButton('⏹')
        stop_btn.setFixedWidth(40)
        stop_btn.clicked.connect(lambda: (self._finish_crossfade(), self.player.stop()))
        self.player_track_lbl = QLabel('Player: duplo clique em uma faixa para ouvir')
        self.player_track_lbl.setObjectName('sub')
        self.player_slider = QSlider(Qt.Horizontal)
        self.player_slider.setRange(0, 0)
        self.player_slider.sliderMoved.connect(self._seek)
        self.player_time_lbl = QLabel('00:00')
        self.player_time_lbl.setObjectName('sub')
        pl.addWidget(self.play_btn)
        pl.addWidget(stop_btn)
        pl.addWidget(self.player_track_lbl, stretch=1)
        pl.addWidget(self.player_slider, stretch=1)
        pl.addWidget(self.player_time_lbl)
        layout.addWidget(pcard)

        self._attach_deck(self.player)

        self.stack.addWidget(page)

    def _make_settings(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 8, 8)
        layout.setSpacing(12)

        box = self._card(layout)
        box.addWidget(QLabel('<b>Pasta padrão e pós-processamento</b>'))
        out = QHBoxLayout()
        self.path_box = QLineEdit(str(self.base))
        out.addWidget(self.path_box, stretch=1)
        browse = ZButton('Escolher...')
        browse.clicked.connect(self.select_folder)
        out.addWidget(browse)
        box.addLayout(out)

        self.covers = ZCheckBox('Incorporar capa do álbum (1280px) e metadados completos')
        self.covers.setChecked(self.settings.value('covers', 'true') == 'true')
        box.addWidget(self.covers)

        self.replaygain_chk = ZCheckBox('Aplicar ReplayGain (nivelar volume)')
        self.replaygain_chk.setChecked(self.settings.value('applyReplayGain', 'false') == 'true')
        box.addWidget(self.replaygain_chk)

        self.lrc_chk = ZCheckBox('Exportar letras (.lrc) quando disponível')
        self.lrc_chk.setChecked(self.settings.value('extractLrc', 'false') == 'true')
        box.addWidget(self.lrc_chk)

        self.compact_copy_chk = ZCheckBox('Gerar cópia compacta p/ celular (Opus 160k)')
        self.compact_copy_chk.setChecked(self.settings.value('autoCompactCopy', 'false') == 'true')
        box.addWidget(self.compact_copy_chk)

        save = ZButton('Salvar configurações')
        save.setObjectName('primary')
        save.clicked.connect(self.save_settings)
        box.addWidget(save)

        acc = self._card(layout)
        acc.addWidget(QLabel('<b>Conta TIDAL & Ferramentas</b>'))
        login = ZButton('Configurar Token / Login TIDAL (FLAC)')
        login.clicked.connect(self.tidal_login)
        acc.addWidget(login)
        test = ZButton('Verificar ferramentas instaladas')
        test.clicked.connect(lambda: (clear_executable_cache(), self._refresh_deps(force_token_refresh=True)))
        acc.addWidget(test)
        self.deps_label = QLabel('Verificando ferramentas...')
        self.deps_label.setWordWrap(True)
        self.deps_label.setObjectName('sub')
        acc.addWidget(self.deps_label)

        play = self._card(layout)
        play.addWidget(QLabel('<b>Reprodução, integrações e aparência</b>'))
        prow = FlowLayout(spacing=8)
        b_audio = ZButton('🎚 Áudio: EQ, tom, velocidade, crossfade')
        b_audio.clicked.connect(self.open_audio_settings)
        b_sp = ZButton('Spotify: conectar / desconectar')
        b_sp.clicked.connect(self.connect_spotify)
        b_ai = ZButton('Tradução de letras com IA')
        b_ai.clicked.connect(self.open_ai_settings)
        for b in (b_audio, b_sp, b_ai):
            prow.addWidget(b)
        play.addLayout(prow)
        self.anim_chk = ZCheckBox('Animações de transição entre telas')
        self.anim_chk.setChecked(str(self.settings.value('animations', 'true')) == 'true')
        self.anim_chk.toggled.connect(lambda on: self.settings.setValue('animations', 'true' if on else 'false'))
        play.addWidget(self.anim_chk)

        self.reduce_motion_chk = ZCheckBox('Reduzir movimento (acessibilidade) — desliga animações não essenciais')
        self.reduce_motion_chk.setChecked(ui_motion.reduced_motion())

        def _on_reduce_motion(on):
            self.settings.setValue('reduceMotion', 'true' if on else 'false')
            ui_motion.set_reduced_motion(on)
        self.reduce_motion_chk.toggled.connect(_on_reduce_motion)
        play.addWidget(self.reduce_motion_chk)

        self.clip_links_chk = ZCheckBox('Oferecer para baixar links de música copiados (ao voltar para o programa)')
        self.clip_links_chk.setChecked(str(self.settings.value('detectClipboardLinks', 'true')) == 'true')
        self.clip_links_chk.toggled.connect(
            lambda on: self.settings.setValue('detectClipboardLinks', 'true' if on else 'false'))
        play.addWidget(self.clip_links_chk)
        hint = QLabel('Atalhos: Ctrl+K busca • F1 lista de atalhos • Ctrl+Shift+D modo diagnóstico • '
                      'solte links de música na janela para adicioná-los')
        hint.setObjectName('sub')
        play.addWidget(hint)

        hz_lbl = QLabel(f'Taxa de atualização detectada: {ui_motion.refresh_hz():.0f} Hz '
                        f'(animações contínuas a ~{ui_motion.frame_interval_ms()} ms/quadro)')
        hz_lbl.setObjectName('sub')
        play.addWidget(hz_lbl)

        bk = self._card(layout)
        bk.addWidget(QLabel('<b>Backup das configurações</b>'))
        bk.addWidget(QLabel('Salva preferências, favoritos e ajustes num arquivo .json para levar a outro PC. '
                            'Senhas e tokens (TIDAL, Spotify, IA) ficam no cofre do Windows e não entram no arquivo.'))
        brow = FlowLayout(spacing=8)
        b_exp = ZButton('Exportar configurações…')
        b_exp.clicked.connect(self.export_settings)
        b_imp = ZButton('Importar configurações…')
        b_imp.clicked.connect(self.import_settings)
        brow.addWidget(b_exp)
        brow.addWidget(b_imp)
        bk.addLayout(brow)

        layout.addStretch()
        scroll.setWidget(page)
        self.stack.addWidget(scroll)

    def _make_explore(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        hdr_row = QHBoxLayout()
        hdr = QLabel('Explorar TIDAL')
        hdr.setObjectName('headline')
        hdr_row.addWidget(hdr)
        hdr_row.addSpacing(12)
        self.explore_search_input = QLineEdit()
        self.explore_search_input.setPlaceholderText('Buscar músicas, artistas ou álbuns no TIDAL...')
        self.explore_search_input.setMinimumWidth(260)
        self.explore_search_input.returnPressed.connect(self.explore_search_tidal)
        hdr_row.addWidget(self.explore_search_input, stretch=1)
        b_go = ZButton('🔍 Buscar')
        b_go.setObjectName('primary')
        b_go.clicked.connect(self.explore_search_tidal)
        hdr_row.addWidget(b_go)
        layout.addLayout(hdr_row)

        chips_row = FlowLayout(spacing=6)
        b_home = ZButton('🏠 Meu TIDAL')
        b_home.setObjectName('chip')
        b_home.clicked.connect(self.explore_load_home)
        chips_row.addWidget(b_home)
        curation_cats = [
            ('🎹 Eletrônica', 'eletronica', 'Eletrônica Global'),
            ('🎸 Rock && Indie', 'rock_indie', 'Rock & Indie'),
            ('🇧🇷 MPB && Brasil', 'mpb_brasil', 'MPB & Brasil'),
            ('🔥 Lançamentos', 'lancamentos', 'Lançamentos TIDAL'),
            ('🌍 Top Mundo', 'top_mundo', 'Top Mundo'),
            ('💎 Hi-Res', 'hires', 'Masters Hi-Res'),
            ('✨ Para Você', 'gosto_pessoal', 'Feito Para Você (Zero Duplicadas)'),
        ]
        for label, slug, title_disp in curation_cats:
            ch = ZButton(label)
            ch.setObjectName('chip')
            ch.clicked.connect(lambda _=False, s=slug, td=title_disp: self.explore_load_curated(s, td))
            chips_row.addWidget(ch)
        chips_row.addStretch()
        layout.addLayout(chips_row)

        self.explore_mixes_list = QListWidget()
        self.explore_mixes_list.setViewMode(QListWidget.IconMode)
        self.explore_mixes_list.setFlow(QListWidget.LeftToRight)
        self.explore_mixes_list.setWrapping(False)
        self.explore_mixes_list.setResizeMode(QListWidget.Adjust)
        self.explore_mixes_list.setMovement(QListWidget.Static)
        self.explore_mixes_list.setGridSize(QSize(172, 180))
        self.explore_mixes_list.setMaximumHeight(192)
        self.explore_mixes_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.explore_mixes_list.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.explore_mixes_list.setVisible(False)
        self.explore_mixes_list.itemClicked.connect(self._on_explore_mix_clicked)
        layout.addWidget(self.explore_mixes_list)

        # TIDAL Panoramic Playlist Hero
        self.explore_hero = QFrame()
        self.explore_hero.setObjectName('hero')
        self.explore_hero.setFixedHeight(132)
        hl = QHBoxLayout(self.explore_hero)
        hl.setContentsMargins(16, 12, 16, 12)
        hl.setSpacing(16)
        self.explore_hero_cover = AnimatedCoverLabel('♦')
        self.explore_hero_cover.setObjectName('coverthumb')
        self.explore_hero_cover.setFixedSize(106, 106)
        self.explore_hero_cover.setAlignment(Qt.AlignCenter)
        self.explore_hero_cover.setStyleSheet('background:#121218; border:1px solid #262632; border-radius:8px; color:#D4AF37; font-size:34px;')
        hl.addWidget(self.explore_hero_cover)
        ht = QVBoxLayout()
        ht.setSpacing(4)
        self.explore_hero_badge = QLabel('EXPLORAR TIDAL & CURADORIA')
        self.explore_hero_badge.setStyleSheet('font-size:10px; font-weight:800; color:#D4AF37; letter-spacing:0.8px;')
        self.explore_hero_title = QLabel('Conecte seu Token ou escolha um gênero acima')
        self.explore_hero_title.setStyleSheet('font-size:20px; font-weight:900; color:#ffffff;')
        self.explore_status_lbl = QLabel('Conecte seu Token TIDAL para explorar playlists, ouvir online e gerar recomendações sem duplicar.')
        self.explore_status_lbl.setObjectName('sub')
        ht.addWidget(self.explore_hero_badge)
        ht.addWidget(self.explore_hero_title)
        ht.addWidget(self.explore_status_lbl)

        h_btns = QHBoxLayout()
        h_btns.setSpacing(8)
        b_play_all = ZButton('▶ Reproduzir Tudo')
        b_play_all.setObjectName('primary')
        _attach_hover_glow(b_play_all, '#D4AF37')
        b_play_all.clicked.connect(self.explore_play_all)
        b_shuf = ZButton('🔀 Aleatório')
        b_shuf.setObjectName('chip')
        b_shuf.clicked.connect(self.explore_play_shuffle)
        b_sim = ZButton('✨ Semelhantes')
        b_sim.setObjectName('chip')
        b_sim.clicked.connect(self.explore_similar_selected)
        b_chk_toggle = ZButton('☑ Marcar Todas')
        b_chk_toggle.setObjectName('chip')
        b_chk_toggle.clicked.connect(self._explore_toggle_all_checked)
        b_dl = ZButton('⬇ Baixar Selecionadas (FLAC)')
        b_dl.setObjectName('chip')
        b_dl.clicked.connect(self.explore_download_selected)
        for btn in (b_play_all, b_shuf, b_sim, b_chk_toggle, b_dl):
            h_btns.addWidget(btn)
        h_btns.addStretch()
        ht.addLayout(h_btns)
        hl.addLayout(ht, stretch=1)
        layout.addWidget(self.explore_hero)

        self.explore_table = QTableWidget(0, 5)
        self.explore_table.setHorizontalHeaderLabels(['Faixa / Capa', 'Título', 'Artista', 'Álbum', 'Qualidade'])
        self.explore_table.verticalHeader().setVisible(False)
        self.explore_table.verticalHeader().setDefaultSectionSize(46)
        self.explore_table.setShowGrid(False)
        self.explore_table.setIconSize(QSize(38, 38))
        self.explore_table.setAlternatingRowColors(True)
        self.explore_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.explore_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.explore_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.explore_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.explore_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.explore_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.explore_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.explore_table.doubleClicked.connect(self.explore_play_selected)
        layout.addWidget(self.explore_table, stretch=1)

        self.stack.addWidget(page)

    def _make_now_playing(self):
        self.now_playing_page = QFrame()
        self.now_playing_page.setObjectName('nowplaying')
        self.now_playing_page.setStyleSheet(
            'QFrame#nowplaying { background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #262218, stop:0.65 #12100c, stop:1 #060608); border-radius:0px; }'
        )
        outer_np = QVBoxLayout(self.now_playing_page)
        outer_np.setContentsMargins(28, 14, 28, 16)
        outer_np.setSpacing(10)

        top_bar = QHBoxLayout()
        top_bar.setSpacing(8)
        b_back = ZButton('  Voltar')
        b_back.setObjectName('np_tab')
        b_back.setIcon(_make_player_icon('chevron_left', '#ffffff', 18))
        b_back.setIconSize(QSize(18, 18))
        b_back.setStyleSheet('QPushButton { background: rgba(25,25,31,0.88); border: 1px solid rgba(255,255,255,0.22); border-radius: 17px; padding: 6px 16px 6px 10px; color: #ffffff; font-weight: 700; font-size: 13px; } QPushButton:hover { background: rgba(255,255,255,0.18); }')
        b_back.setToolTip('Voltar para Músicas (Esc)')
        b_back.clicked.connect(self._toggle_now_playing_fullscreen)
        self.np_badge_lbl = QLabel('POWERAMP HI-RES • TIDAL PLAYER')
        self.np_badge_lbl.setStyleSheet(
            'background: rgba(0,0,0,0.28); border: 1px solid rgba(255,255,255,0.16); '
            'border-radius: 14px; padding: 4px 12px; color: rgba(255,255,255,0.88); font-size: 11px; font-weight: 700;'
        )
        self.np_tab_similar = ZButton('Músicas semelhantes')
        self.np_tab_similar.setObjectName('np_tab')
        self.np_tab_similar.setCheckable(True)
        self.np_tab_similar.clicked.connect(lambda: self._open_np_drawer('similar'))
        self.np_tab_credits = ZButton('Créditos')
        self.np_tab_credits.setObjectName('np_tab')
        self.np_tab_credits.setCheckable(True)
        self.np_tab_credits.clicked.connect(lambda: self._open_np_drawer('credits'))
        self.np_tab_lyrics = ZButton('Letras')
        self.np_tab_lyrics.setObjectName('np_tab')
        self.np_tab_lyrics.setCheckable(True)
        self.np_tab_lyrics.clicked.connect(lambda: self._open_np_drawer('lyrics'))
        self.np_eq_btn = ZButton('🎛 EQ: Flat')
        self.np_eq_btn.setObjectName('np_tab')
        self.np_eq_btn.setToolTip('Alternar preset Equalizador Poweramp (Flat, Bass, Eletrônica, Rock, Vocal)')
        self.np_eq_btn.clicked.connect(self._cycle_eq_preset)
        b_np_m3u = ZButton('.m3u8 Poweramp')
        b_np_m3u.setObjectName('np_tab')
        b_np_m3u.clicked.connect(self._export_library_m3u8)

        top_bar.addWidget(b_back)
        top_bar.addWidget(self.np_badge_lbl)
        top_bar.addStretch()
        top_bar.addWidget(self.np_tab_similar)
        top_bar.addWidget(self.np_tab_credits)
        top_bar.addWidget(self.np_tab_lyrics)
        top_bar.addWidget(self.np_eq_btn)
        top_bar.addWidget(b_np_m3u)
        outer_np.addLayout(top_bar)

        mid = QHBoxLayout()
        mid.setContentsMargins(16, 8, 16, 8)
        mid.setSpacing(44)

        center_col = QVBoxLayout()
        center_col.setAlignment(Qt.AlignCenter)
        center_col.setSpacing(10)
        self.np_cover_lbl = AnimatedCoverLabel('♦')
        self.np_cover_lbl.setObjectName('coverthumb')
        self.np_cover_lbl.setFixedSize(460, 460)
        self.np_cover_lbl.setAlignment(Qt.AlignCenter)
        self.np_cover_lbl.setStyleSheet('background: rgba(0,0,0,0.32); border:none; border-radius:8px; color:#D4AF37; font-size:84px;')
        center_col.addWidget(self.np_cover_lbl, alignment=Qt.AlignCenter)

        self.np_waveform = PowerampWaveformBar('poweramp-np')
        self.np_waveform.setFixedHeight(28)
        self.np_waveform.setFixedWidth(460)
        self.np_waveform.seekRequested.connect(self._seek)
        center_col.addWidget(self.np_waveform, alignment=Qt.AlignCenter)

        self.np_title_lbl = QLabel('Nenhuma faixa tocando')
        self.np_title_lbl.setAlignment(Qt.AlignCenter)
        self.np_title_lbl.setMinimumWidth(460)
        self.np_title_lbl.setWordWrap(False)
        self.np_title_lbl.setStyleSheet('font-size:17px; font-weight:800; color: rgba(255,255,255,0.92); background: transparent;')
        center_col.addWidget(self.np_title_lbl)

        self.np_artist_lbl = QLabel('Selecione uma faixa local ou do Explorar TIDAL')
        self.np_artist_lbl.setAlignment(Qt.AlignCenter)
        self.np_artist_lbl.setStyleSheet('font-size:13px; color: rgba(255,255,255,0.68); background: transparent;')
        center_col.addWidget(self.np_artist_lbl)

        # Hidden stub reference kept compatible with _on_player_state
        self.np_play_btn = ZButton()
        self.np_play_btn.setVisible(False)
        mid.addLayout(center_col, stretch=1)

        self.np_drawer = QFrame()
        self.np_drawer.setObjectName('npdrawer')
        self.np_drawer.setStyleSheet('QFrame#npdrawer { background: transparent; border: none; }')
        self.np_drawer.setVisible(False)
        dl = QVBoxLayout(self.np_drawer)
        dl.setContentsMargins(10, 4, 10, 4)
        dl.setSpacing(10)

        self.np_drawer_hdr = QWidget()
        self.np_drawer_hdr.setStyleSheet('background: transparent;')
        dr_top = QHBoxLayout(self.np_drawer_hdr)
        dr_top.setContentsMargins(4, 4, 4, 4)
        self.np_drawer_title = QLabel('Músicas semelhantes')
        self.np_drawer_title.setStyleSheet('font-weight:800; font-size:16px; color:#ffffff; background: transparent;')
        b_close_dr = ZButton('✕')
        b_close_dr.setObjectName('np_tab')
        b_close_dr.clicked.connect(lambda: self._open_np_drawer(self._np_active_mode or 'similar'))
        dr_top.addWidget(self.np_drawer_title)
        dr_top.addStretch()
        dr_top.addWidget(b_close_dr)
        dl.addWidget(self.np_drawer_hdr)

        self.np_lyrics_view = SyncedLyricsView()
        self.np_lyrics_view.seekRequested.connect(self._seek)
        self.np_lyrics_view.offsetChanged.connect(self._on_lyrics_offset_changed)
        self.np_lyrics_view.setVisible(False)
        dl.addWidget(self.np_lyrics_view, stretch=1)

        # Ajuste manual de sincronização (offset por música, salvo no cache de letras)
        self.np_sync_bar = QFrame()
        self.np_sync_bar.setObjectName('glasspill')
        sync_l = QHBoxLayout(self.np_sync_bar)
        sync_l.setContentsMargins(10, 4, 10, 4)
        sync_l.setSpacing(6)
        sync_cap = QLabel('Sincronia da letra')
        sync_cap.setObjectName('sub')
        sync_l.addWidget(sync_cap)
        for txt, delta, tip in (('−0.5 s', -500, 'Atrasar a letra em 0,5 s'), ('−0.1', -100, 'Atrasar 0,1 s'),
                                ('+0.1', 100, 'Adiantar 0,1 s'), ('+0.5 s', 500, 'Adiantar a letra em 0,5 s')):
            b_off = ZButton(txt)
            b_off.setObjectName('chip')
            b_off.setToolTip(tip)
            b_off.clicked.connect(lambda _=False, d=delta: self.np_lyrics_view.nudge_offset(d))
            sync_l.addWidget(b_off)
        self.np_sync_lbl = QLabel(format_offset(0))
        self.np_sync_lbl.setObjectName('goldlabel')
        self.np_sync_lbl.setMinimumWidth(110)
        self.np_sync_lbl.setAlignment(Qt.AlignCenter)
        sync_l.addWidget(self.np_sync_lbl)
        b_off_reset = ZButton('Restaurar')
        b_off_reset.setObjectName('chip')
        b_off_reset.setToolTip('Voltar à sincronia original da letra')
        b_off_reset.clicked.connect(lambda: self.np_lyrics_view.set_user_offset(0))
        sync_l.addWidget(b_off_reset)
        sync_l.addStretch()
        self.np_romaji_btn = ZButton('Pronúncia')
        self.np_romaji_btn.setObjectName('chip')
        self.np_romaji_btn.setCheckable(True)
        self.np_romaji_btn.setToolTip('Mostrar a pronúncia (romaji / romanização) abaixo de letras em japonês e coreano')
        self.np_romaji_btn.toggled.connect(lambda on: self.np_lyrics_view.set_show(romaji=on))
        self.np_romaji_btn.setVisible(False)
        sync_l.addWidget(self.np_romaji_btn)
        self.np_transl_btn = ZButton('Traduzir')
        self.np_transl_btn.setObjectName('chip')
        self.np_transl_btn.setCheckable(True)
        self.np_transl_btn.setToolTip('Tradução da letra para português com IA (use sua própria chave)')
        self.np_transl_btn.toggled.connect(self._toggle_lyrics_translation)
        sync_l.addWidget(self.np_transl_btn)
        b_card = ZButton('Cartão')
        b_card.setObjectName('chip')
        b_card.setToolTip('Criar um cartão com trechos da letra para compartilhar')
        b_card.clicked.connect(self.open_lyrics_card)
        sync_l.addWidget(b_card)
        self.np_sync_bar.setVisible(False)
        dl.addWidget(self.np_sync_bar)

        # Hidden plain-text fallback stub
        self.np_lyrics_box = QPlainTextEdit()
        self.np_lyrics_box.setVisible(False)

        # Credits View (scrollable transparent card)
        self.np_credits_scroll = QScrollArea()
        self.np_credits_scroll.setWidgetResizable(True)
        self.np_credits_scroll.setFrameShape(QFrame.NoFrame)
        self.np_credits_scroll.setStyleSheet('QScrollArea { background: transparent; border: none; }')
        self.np_credits_scroll.setVisible(False)
        self.np_credits_lbl = QLabel('Carregando créditos...')
        self.np_credits_lbl.setWordWrap(True)
        self.np_credits_lbl.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.np_credits_lbl.setStyleSheet(
            'background: rgba(0,0,0,0.34); border: 1px solid rgba(255,255,255,0.10); border-radius: 12px; '
            'padding: 18px; color: #F2F0E8; font-size: 14px; line-height: 1.45;'
        )
        self.np_credits_scroll.setWidget(self.np_credits_lbl)
        dl.addWidget(self.np_credits_scroll, stretch=1)

        # "Música e Rádio" Header Card above similar tracks
        self.np_radio_card = QFrame()
        self.np_radio_card.setStyleSheet('QFrame { background: rgba(0,0,0,0.34); border-radius: 10px; border: 1px solid rgba(255,255,255,0.10); }')
        self.np_radio_card.setVisible(False)
        rc_l = QHBoxLayout(self.np_radio_card)
        rc_l.setContentsMargins(12, 10, 12, 10)
        rc_l.setSpacing(10)
        self.np_radio_thumb = QLabel('♫')
        self.np_radio_thumb.setObjectName('coverthumb')
        self.np_radio_thumb.setFixedSize(44, 44)
        self.np_radio_thumb.setAlignment(Qt.AlignCenter)
        self.np_radio_thumb.setStyleSheet('background: rgba(255,255,255,0.08); border-radius: 6px; color: #D4AF37; font-size: 18px;')
        rc_l.addWidget(self.np_radio_thumb)
        rc_tx = QVBoxLayout()
        rc_tx.setSpacing(2)
        self.np_radio_title = QLabel('Música e Rádio')
        self.np_radio_title.setStyleSheet('font-weight: 800; font-size: 14px; color: #ffffff; background: transparent;')
        self.np_radio_sub = QLabel('Estação semelhante sem faixas repetidas')
        self.np_radio_sub.setStyleSheet('font-size: 12px; color: rgba(255,255,255,0.68); background: transparent;')
        rc_tx.addWidget(self.np_radio_title)
        rc_tx.addWidget(self.np_radio_sub)
        rc_l.addLayout(rc_tx, stretch=1)
        dl.addWidget(self.np_radio_card)

        self.np_similar_list = QListWidget()
        self.np_similar_list.setIconSize(QSize(40, 40))
        self.np_similar_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.np_similar_list.setStyleSheet(
            'QListWidget { background: rgba(0,0,0,0.34); border-radius: 12px; padding: 6px; border: 1px solid rgba(255,255,255,0.10); }'
            'QListWidget::item { padding: 4px; border-radius: 8px; color: #ffffff; }'
            'QListWidget::item:hover { background: rgba(255,255,255,0.12); }'
        )
        self.np_similar_list.itemDoubleClicked.connect(self._on_np_similar_double_clicked)
        dl.addWidget(self.np_similar_list, stretch=1)

        self.np_drawer_dl_btn = ZButton('⬇ Baixar Semelhantes (FLAC)')
        self.np_drawer_dl_btn.setObjectName('primary')
        self.np_drawer_dl_btn.clicked.connect(self._download_np_similar_tracks)
        dl.addWidget(self.np_drawer_dl_btn)

        mid.addWidget(self.np_drawer, stretch=1)
        outer_np.addLayout(mid, stretch=1)
        self.stack.addWidget(self.now_playing_page)

    def _current_threads(self) -> int:
        val = self.download_threads.currentData() if hasattr(self, 'download_threads') else DEFAULT_THREADS
        return int(val or DEFAULT_THREADS)

    def _is_flat_download(self) -> bool:
        if hasattr(self, 'flat_download_chk'):
            return self.flat_download_chk.isChecked()
        return self.settings.value('flatDownloadFolder', 'true') == 'true'

    def choose_base(self) -> Path:
        text = self.path_box.text().strip() if hasattr(self, 'path_box') else str(self.base)
        target = Path(text or str(self.base))
        target.mkdir(parents=True, exist_ok=True)
        return target

    def _sync_folder_labels(self):
        if hasattr(self, 'dl_folder_label'):
            self.dl_folder_label.setText(f'Pasta de destino: {self.base}')
        if hasattr(self, 'bottom_sub') and not self.active:
            self.bottom_sub.setText(f'Pasta: {self.base}')

    def pick_download_folder(self):
        chosen = QFileDialog.getExistingDirectory(self, 'Escolher pasta para salvar downloads', str(self.base))
        if chosen:
            self.base = Path(chosen)
            self.base.mkdir(parents=True, exist_ok=True)
            if hasattr(self, 'path_box'):
                self.path_box.setText(str(self.base))
            self.settings.setValue('output', str(self.base))
            self._sync_folder_labels()

    def select_folder(self):
        self.pick_download_folder()

    def _max_concurrent_jobs(self) -> int:
        for job in self.active_jobs.values():
            u = str(job.get('url') or '')
            if '/playlist/' in u or '/album/' in u or '/mix/' in u or '(' in str(job.get('disp') or ''):
                return 1
        val = self.concurrent_combo.currentData() if hasattr(self, 'concurrent_combo') else 1
        return max(1, min(int(val or 1), 4))

    def _rename_preset(self) -> str:
        if hasattr(self, 'rename_preset_combo'):
            return str(self.rename_preset_combo.currentData() or 'flat_artist')
        return 'flat_artist' if self._is_flat_download() else 'organized'

    def _run_bg(self, fn, on_done):
        job = BgWorker(fn, self)
        self.bg_workers.add(job)
        job.done.connect(on_done)
        job.finished.connect(lambda j=job: (self.bg_workers.discard(j), j.deleteLater()))
        job.start()

    def save_settings(self):
        try:
            root = self.choose_base()
            self.base = root
            self.settings.setValue('output', str(root))
            self.settings.setValue('covers', 'true' if self.covers.isChecked() else 'false')
            self.settings.setValue('qualityIndex', self.quality.currentIndex())
            self.settings.setValue('spotifyQuality', self.spotify_quality.currentData())
            self.settings.setValue('downloadThreads', self._current_threads())
            self.settings.setValue('maxConcurrentJobs', self._max_concurrent_jobs())
            self.settings.setValue('renamePreset', self._rename_preset())
            self.settings.setValue('flatDownloadFolder', 'true' if self._is_flat_download() else 'false')
            if hasattr(self, 'skip_existing_chk'):
                self.settings.setValue('skipDuplicates', 'true' if self.skip_existing_chk.isChecked() else 'false')
            if hasattr(self, 'replaygain_chk'):
                self.settings.setValue('applyReplayGain', 'true' if self.replaygain_chk.isChecked() else 'false')
            if hasattr(self, 'lrc_chk'):
                self.settings.setValue('extractLrc', 'true' if self.lrc_chk.isChecked() else 'false')
            if hasattr(self, 'compact_copy_chk'):
                self.settings.setValue('autoCompactCopy', 'true' if self.compact_copy_chk.isChecked() else 'false')
            self._sync_folder_labels()
            QMessageBox.information(self, APP, 'Configurações salvas.')
        except Exception as exc:
            QMessageBox.warning(self, APP, str(exc))

    def _refresh_live_dots(self):
        active_dl = bool(getattr(self, 'active_jobs', None)) and not self.pause_event.is_set()
        playing = (hasattr(self, 'player') and self.player.playbackState() == QMediaPlayer.PlayingState)
        logged = bool(getattr(self, '_tidal_logged', False))
        if hasattr(self, 'top_status_dot'):
            if active_dl or playing:
                self.top_status_dot.set_state('#D4AF37', pulsing=True)
            elif logged:
                self.top_status_dot.set_state('#10b981', pulsing=False)
            else:
                self.top_status_dot.set_state('#f59e0b', pulsing=False)
        if hasattr(self, 'bottom_status_dot'):
            self.bottom_status_dot.set_state('#D4AF37' if active_dl else '#f59e0b', pulsing=active_dl)

    def _apply_deps_ui(self, info: dict, tiddl_bin: str | None, spotdl_bin: str | None, ytdlp_bin: str | None, ffmpeg_bin: str | None):
        logged = bool(info.get('connected'))
        self._tidal_logged = logged
        exp_warn = False
        if logged:
            uid = info.get('user_id') or 'ativo'
            cc = info.get('country_code') or 'BR'
            exp_lbl, exp_warn = token_expiry_summary(info)
            if info.get('lossless_16_blocked'):
                badge_txt = f'TIDAL: {cc} (só 24-bit — reconecte p/ 16-bit FLAC)'
                detail_txt = (
                    f'⚠ Token antigo (Conta {uid} • {cc}): faixas 16-bit saem M4A.\n'
                    'Clique abaixo para reconectar e destravar 100% FLAC!'
                )
                pill_obj = 'pillwarn'
                top_txt = f'⚠ TIDAL ({cc} • reconectar)'
            else:
                mode_lbl = 'FLAC 16+24-bit Híbrido' if info.get('hires_token') else 'FLAC 16/24-bit'
                badge_txt = f'TIDAL FLAC: {cc} ({exp_lbl})'
                detail_txt = f'Token ativo (Conta: {uid} • {cc} • {exp_lbl}).\nPronto para {mode_lbl}.'
                pill_obj = 'pillwarn' if exp_warn else 'pill'
                top_txt = f'🔑 TIDAL ({cc} • {exp_lbl})'
        else:
            badge_txt = 'TIDAL: Token pendente'
            detail_txt = 'Clique abaixo para fazer login no navegador ou colar seu Token TIDAL.'
            pill_obj = 'pillwarn'
            top_txt = '🔑 Conectar TIDAL'

        if hasattr(self, 'dl_tidal_label'):
            self.dl_tidal_label.setText(badge_txt)
            if self.dl_tidal_label.objectName() != pill_obj:
                self.dl_tidal_label.setObjectName(pill_obj)
                self.dl_tidal_label.style().unpolish(self.dl_tidal_label)
                self.dl_tidal_label.style().polish(self.dl_tidal_label)
        if hasattr(self, 'top_tidal_btn'):
            self.top_tidal_btn.setText(top_txt)
            self.top_tidal_btn.setToolTip(detail_txt)
        if hasattr(self, 'right_tidal_detail'):
            self.right_tidal_detail.setText(detail_txt)
        if hasattr(self, 'deps_label'):
            self.deps_label.setText(
                f'tiddl: {"OK" if tiddl_bin else "ausente"}  •  '
                f'spotDL: {"OK" if spotdl_bin else "ausente"}  •  '
                f'yt-dlp: {"OK" if ytdlp_bin else "ausente"}  •  '
                f'FFmpeg: {"OK" if ffmpeg_bin else "ausente"}'
            )
        if logged:
            now = time.monotonic()
            if (
                hasattr(self, 'sidebar_playlists_list')
                and (self.sidebar_playlists_list.count() == 0 or (now - self._last_sidebar_pl_ts) > 60.0)
            ):
                self._last_sidebar_pl_ts = now
                self._load_sidebar_tidal_playlists()
            if (
                hasattr(self, 'explore_table') and self.explore_table.rowCount() == 0
                and QApplication.platformName() != 'offscreen'
                and '--build-check' not in sys.argv
                and '--verify-frozen-tidal' not in sys.argv
                and not getattr(self, '_home_loaded_once', False)
            ):
                self._home_loaded_once = True
                QTimer.singleShot(250, self.explore_load_home)
        elif hasattr(self, 'sidebar_playlists_list'):
            self.sidebar_playlists_list.clear()
        self._refresh_live_dots()
        return exp_warn

    def _refresh_deps(self, force_token_refresh: bool = False):
        t0 = time.perf_counter()
        tiddl_bin = executable('tiddl')
        spotdl_bin = executable('spotdl')
        ytdlp_bin = executable('yt-dlp')
        ffmpeg_bin = executable('ffmpeg')
        info = read_tidal_token_info()
        exp_warn = self._apply_deps_ui(info, tiddl_bin, spotdl_bin, ytdlp_bin, ffmpeg_bin)
        log_perf('DEPS_REFRESH', stage='local', ms=int((time.perf_counter() - t0) * 1000))

        now = time.monotonic()
        need_net = force_token_refresh or (
            QApplication.platformName() != 'offscreen'
            and '--build-check' not in sys.argv
            and '--verify-frozen-tidal' not in sys.argv
            and ((now - self._last_token_refresh_ts) > 120.0 or exp_warn)
        )
        if need_net:
            self._last_token_refresh_ts = now

            def task_net():
                return refresh_tidal_token_if_needed(music_dir=self.base)

            def done_net(fresh_info, err):
                if err or not isinstance(fresh_info, dict):
                    return
                if fresh_info != info or force_token_refresh:
                    self._apply_deps_ui(
                        fresh_info,
                        executable('tiddl'),
                        executable('spotdl'),
                        executable('yt-dlp'),
                        executable('ffmpeg'),
                    )

            self._run_bg(task_net, done_net)

    def tidal_login(self):
        dlg = TidalTokenDialog(self)
        dlg.tokenUpdated.connect(self._refresh_deps)
        dlg.exec()
        self._refresh_deps()

    def make_env_dict(self, svc: str = '') -> dict[str, str]:
        env = os.environ.copy()
        env['PYTHONIOENCODING'] = 'utf-8'
        env['PYTHONUTF8'] = '1'
        extra_dirs = [str(Path(sys.executable).resolve().parent)]
        ffmpeg_bin = executable('ffmpeg')
        if ffmpeg_bin:
            extra_dirs.append(str(Path(ffmpeg_bin).resolve().parent))
        cur = env.get('PATH', '')
        prefix = os.pathsep.join(d for d in dict.fromkeys(extra_dirs) if d)
        if prefix:
            env['PATH'] = prefix + (os.pathsep + cur if cur else '')
        if svc == 'TIDAL':
            env['TIDDL_PATH'] = str(app_data() / 'tiddl')
            custom_auth = get_tiddl_auth_client()
            if custom_auth:
                env['TIDDL_AUTH'] = custom_auth
        return env

    def prepare_tiddl(self, root: Path, tiddl_bin: str | None = None,
                      music_dir: Path | None = None, flat_mode: bool = False,
                      rename_preset: str = '') -> int:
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
            rename_preset=rename_preset,
        )
        return major

    def open_playlist_preview(self):
        raw_links = [s.strip() for s in self.links.toPlainText().splitlines() if s.strip()]
        if not raw_links:
            QMessageBox.information(self, APP, 'Cole um link de playlist ou álbum na caixa de links para pré-visualizar.')
            return
        dlg = PlaylistPreviewDialog(self, raw_links[0])
        try:
            if dlg.exec() == QDialog.Accepted and dlg.selected_urls:
                for w in list(getattr(dlg, '_workers', ())):
                    w.wait(1500)
                entries = getattr(dlg, 'selected_entries', [(u, u) for u in dlg.selected_urls])
                btitle = getattr(dlg, 'preview_title', 'Seleção') or 'Seleção'
                all_tracks = getattr(dlg, 'tracks', []) or []
                if all_tracks:
                    self._preview_cache[dlg.url] = {'title': btitle, 'tracks': list(all_tracks)}
                    for tr in all_tracks:
                        tid_k = _tidal_track_id(tr)
                        if tid_k:
                            self._track_hints_map[tid_k] = tr
                orig_svc, orig_url = can_submit_url(dlg.url, lossless_only=False)
                tidal_urls = [u for u, _ in entries if 'tidal.com/track/' in u]
                other_entries = [(u, d) for u, d in entries if 'tidal.com/track/' not in u]

                if len(entries) == len(all_tracks) and len(all_tracks) > 1 and orig_svc in ('TIDAL', 'Spotify', 'YouTube Music', 'Bandcamp', 'SoundCloud'):
                    if not other_entries or orig_svc != 'TIDAL':
                        self._pending_tidal_batch = None
                        self._pending_web_batch = None
                        self._queued_display_names = {orig_url: f'{btitle} ({len(entries)} faixas)', dlg.url: f'{btitle} ({len(entries)} faixas)'}
                        self.links.setPlainText(dlg.url)
                        self.add_jobs()
                        return

                self._pending_tidal_batch = None
                self._pending_web_batch = None
                queued_lines: list[str] = []
                disp_map: dict[str, str] = {}

                if len(tidal_urls) > 1 and read_tidal_token_info().get('connected'):
                    tidal_url_set = set(tidal_urls)
                    sel_tidal_tracks = [dict(tr) for tr in all_tracks if str(tr.get('url') or '').strip() in tidal_url_set]
                    self._pending_tidal_batch = {'key': tidal_urls[0], 'title': btitle, 'urls': tidal_urls, 'tracks': sel_tidal_tracks}
                    disp_map[tidal_urls[0]] = f'{btitle} ({len(tidal_urls)} faixas)'
                    queued_lines.append(tidal_urls[0])
                elif tidal_urls:
                    for u, d in entries:
                        if 'tidal.com/track/' in u:
                            disp_map[u] = d
                            queued_lines.append(u)

                if len(other_entries) > 1 and orig_svc in ('Spotify', 'YouTube Music', 'Bandcamp', 'SoundCloud'):
                    other_urls_set = {u for u, _ in other_entries}
                    sel_dicts = [dict(tr) for tr in all_tracks if str(tr.get('url') or '').strip() in other_urls_set]
                    first_other = other_entries[0][0]
                    self._pending_web_batch = {'key': first_other, 'svc': orig_svc, 'title': btitle, 'tracks': sel_dicts}
                    disp_map[first_other] = f'{btitle} ({len(sel_dicts)} faixas)'
                    queued_lines.append(first_other)
                else:
                    for u, d in other_entries:
                        disp_map[u] = d
                        queued_lines.append(u)

                self._queued_display_names = disp_map
                self.links.setPlainText('\n'.join(queued_lines))
                self.add_jobs()
        finally:
            dlg.deleteLater()

    def download_from_omnibar(self):
        text = self.omni_input.text().strip()
        if not text:
            self._switch(TAB_DOWNLOADS)
            self.links.setFocus()
            return
        low = text.lower()
        looks_like_url = any(k in low for k in ('http://', 'https://', 'spotify:', 'tidal.com/', 'youtu.be/', 'youtube.com/', 'soundcloud.com/', 'bandcamp.com/'))
        if not looks_like_url and hasattr(self, 'explore_search_input'):
            self.explore_search_input.setText(text)
            self.omni_input.clear()
            self._switch(TAB_EXPLORE)
            self.explore_search_tidal()
            return
        existing = self.links.toPlainText().strip()
        self.links.setPlainText(f'{existing}\n{text}'.strip() if existing else text)
        self.omni_input.clear()
        self._switch(TAB_DOWNLOADS)
        self.add_jobs()

    def add_jobs(self):
        try:
            root = self.choose_base()
            self.base = root
            self.settings.setValue('output', str(root))
            self.settings.setValue('covers', 'true' if self.covers.isChecked() else 'false')
            self.settings.setValue('qualityIndex', self.quality.currentIndex())
            self.settings.setValue('spotifyQuality', self.spotify_quality.currentData())
            self.settings.setValue('downloadThreads', self._current_threads())
            preset = self._rename_preset()
            flat_mode = self._is_flat_download() and preset != 'organized'
            self.settings.setValue('flatDownloadFolder', 'true' if self._is_flat_download() else 'false')
            self.settings.setValue('renamePreset', preset)
            self._sync_folder_labels()

            raw_links = [s.strip() for s in self.links.toPlainText().splitlines() if s.strip()]
            if not raw_links:
                QMessageBox.information(self, APP, 'Cole ao menos um link.')
                return

            name_map = getattr(self, '_queued_display_names', {})
            self._queued_display_names = {}
            pending_batch = getattr(self, '_pending_tidal_batch', None)
            self._pending_tidal_batch = None
            pending_web_batch = getattr(self, '_pending_web_batch', None)
            self._pending_web_batch = None
            if not hasattr(self, '_batch_payloads'):
                self._batch_payloads = {}

            skip_dupes = hasattr(self, 'skip_existing_chk') and self.skip_existing_chk.isChecked()
            lib_skipped = 0
            lib_upgrades = 0
            invalid = []
            valid_items = []
            skipped = 0
            for raw in dict.fromkeys(raw_links):
                if pending_batch and raw == pending_batch.get('key'):
                    b_urls = list(pending_batch['urls'])
                    for tr in (pending_batch.get('tracks') or []):
                        tid_k = _tidal_track_id(tr)
                        if tid_k:
                            self._track_hints_map[tid_k] = tr
                    if skip_dupes:
                        filtered = []
                        for bu in b_urls:
                            if self.download_cache.has_valid(f'TIDAL:{bu}'):
                                skipped += 1
                            else:
                                filtered.append(bu)
                        b_urls = filtered
                        # Biblioteca local: ISRC / título / artista / duração / qualidade (inclui arquivos de outras origens)
                        by_url = {str(t.get('url') or '').strip(): t for t in (pending_batch.get('tracks') or [])}
                        known = [(bu, by_url[bu]) for bu in b_urls if bu in by_url]
                        if known:
                            drop, ups = self._filter_existing_tracks([t for _u, t in known], str(self.quality.currentData() or 'max'),
                                                                     pending_batch.get('title') or 'Playlist')
                            drop_urls = {known[i][0] for i in drop}
                            lib_skipped += len(drop_urls)
                            lib_upgrades += ups
                            b_urls = [bu for bu in b_urls if bu not in drop_urls]
                    if not b_urls:
                        continue
                    disp = f"{pending_batch['title']} ({len(b_urls)} faixas)"
                    valid_items.append(('TIDAL', b_urls[0], disp, {
                        'urls': b_urls,
                        'title': pending_batch['title'],
                        'tracks': pending_batch.get('tracks'),
                    }))
                    continue
                if pending_web_batch and raw == pending_web_batch.get('key'):
                    w_tracks = list(pending_web_batch.get('tracks') or [])
                    w_svc = pending_web_batch.get('svc') or 'Spotify'
                    w_title = pending_web_batch.get('title') or w_svc
                    if w_tracks and skip_dupes:
                        drop, ups = self._filter_existing_tracks(w_tracks, str(self.spotify_quality.currentData() or 'm4a_raw'), w_title)
                        lib_skipped += len(drop)
                        lib_upgrades += ups
                        w_tracks = [t for i, t in enumerate(w_tracks) if i not in drop]
                        if not w_tracks:
                            continue
                    if w_tracks:
                        disp = f'{w_title} ({len(w_tracks)} faixas)'
                        valid_items.append((w_svc, raw, disp, {'tracks': w_tracks, 'title': w_title}))
                        continue
                svc, data = can_submit_url(raw, lossless_only=(self.download_policy.currentData() == 'flac'))
                if not svc:
                    invalid.append(raw + ': ' + data)
                    continue
                if skip_dupes and '/track/' in data:
                    cached = self.download_cache.has_valid(f'{svc}:{data}')
                    if cached:
                        skipped += 1
                        continue
                disp = name_map.get(raw) or name_map.get(data) or data
                valid_items.append((svc, data, disp, None))

            batch_dir = make_download_batch_dir(root) if (valid_items and flat_mode) else None
            if batch_dir is not None:
                self.last_download_dir = batch_dir
                self.open_last_btn.setEnabled(True)
                self.open_last_btn.setToolTip(str(batch_dir))

            tidal_q_label = self.quality.currentText().split(':')[0].strip()
            spot_q_label = self.spotify_quality.currentText().split('(')[0].strip()
            count = 0
            self.table.setUpdatesEnabled(False)
            try:
                for svc, data, disp, batch_meta in valid_items:
                    target_dir = batch_dir if batch_dir is not None else (root / svc)
                    q_label = tidal_q_label if svc == 'TIDAL' else ('FLAC/Best' if svc in ('Qobuz', 'Deezer', 'Bandcamp') else spot_q_label)
                    row = self.table.rowCount()
                    self.table.insertRow(row)
                    for col, value in enumerate([svc, disp, q_label, 'Na fila']):
                        self.table.setItem(row, col, QTableWidgetItem(value))
                    if batch_meta is not None:
                        self._batch_payloads[row] = batch_meta
                    self.queue.append((svc, data, row, target_dir, flat_mode, q_label, preset, 0, disp))
                    count += 1
            finally:
                self.table.setUpdatesEnabled(True)

            if skipped:
                self._log(f'ℹ {skipped} faixa(s) já existente(s) no cache/disco foram puladas (anti-duplicata).')
            if lib_skipped:
                self._log(f'ℹ {lib_skipped} faixa(s) já estão na biblioteca em qualidade igual ou melhor e não serão baixadas de novo.')
            if lib_upgrades:
                self._log(f'⬆ {lib_upgrades} faixa(s) existem só em qualidade inferior: baixando a versão melhor.')
            self._update_queue_summary()
            if invalid:
                QMessageBox.warning(self, APP, 'Links ignorados:\n' + '\n'.join(invalid[:8]))
            if count:
                self.links.clear()
                if (
                    hasattr(self, 'suggest_similar_chk') and self.suggest_similar_chk.isChecked()
                    and QApplication.platformName() != 'offscreen'
                    and '--verify-frozen-tidal' not in sys.argv
                ):
                    self._maybe_offer_similar_tracks(valid_items, batch_dir, flat_mode, preset, tidal_q_label)
                if self.pause_event.is_set():
                    self.pause_event.clear()
                    self._sync_pause_buttons()
                self._start_next()
        except Exception as exc:
            QMessageBox.warning(self, APP, str(exc))

    def _log(self, msg: str):
        msg = redact_secrets(str(msg))
        if threading.current_thread() is not threading.main_thread():
            self._log_queue.put(msg)
            return
        self.log.appendPlainText(msg)

    def open_logs_folder(self):
        d = app_data()
        d.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(d)))

    def _enqueue_log(self, msg: str):
        self._log_queue.put(redact_secrets(str(msg)))

    def _drain_log_queue(self):
        if hasattr(self, 'log'):
            batch: list[str] = []
            for _ in range(200):
                try:
                    batch.append(self._log_queue.get_nowait())
                except queue.Empty:
                    break
            if batch:
                self.log.appendPlainText('\n'.join(batch))

        if getattr(self, 'shutting_down', False):
            for q in (self._progress_queue, self._done_queue):
                while True:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        break
            return

        latest_prog: dict[int, dict] = {}
        while True:
            try:
                row, data = self._progress_queue.get_nowait()
                latest_prog[row] = data
            except queue.Empty:
                break
        for row, data in latest_prog.items():
            self._on_worker_progress(row, data)

        while True:
            try:
                row, data = self._done_queue.get_nowait()
            except queue.Empty:
                break
            self._on_worker_finished(row, data)

    def _status(self, row: int, label: str):
        item = self.table.item(row, 3)
        if item:
            item.setText(label)

    def _set_row_name(self, row: int, label: str):
        item = self.table.item(row, 1)
        if item and label:
            item.setText(label)

    def _sync_pause_buttons(self):
        paused = self.pause_event.is_set()
        if hasattr(self, 'pause_btn'):
            self.pause_btn.setText('▶ Retomar Fila' if paused else '⏸ Pausar Fila')
        if hasattr(self, 'bottom_pause_btn'):
            self.bottom_pause_btn.setText('▶' if paused else '⏸')

    def toggle_pause_queue(self):
        if self.pause_event.is_set():
            self.pause_event.clear()
            self._log('▶ Fila retomada.')
            self.bottom_title.setText('Retomando downloads...')
            self._sync_pause_buttons()
            self._start_next()
        else:
            self.pause_event.set()
            self._log('⏸ Fila pausada. Clique em "Retomar" para continuar.')
            self.bottom_title.setText('Fila pausada')
            for r in self.active_jobs:
                self._status(r, 'Pausado')
            self._sync_pause_buttons()

    def _update_queue_summary(self):
        running = len(self.active_jobs)
        max_j = self._max_concurrent_jobs()
        st = ' (PAUSADO)' if self.pause_event.is_set() else ''
        summary = f'Em execução: {running}/{max_j} • Na fila: {len(self.queue)} • {self._current_threads()} conexões{st}'
        if hasattr(self, 'right_queue_summary'):
            self.right_queue_summary.setText(summary)
        if hasattr(self, 'sidebar_queue_lbl'):
            self.sidebar_queue_lbl.setText(summary)
        if hasattr(self, 'bottom_queue_box'):
            self.bottom_queue_box.setVisible(bool(running or self.queue))
        self._refresh_live_dots()

    def _start_next(self):
        self._update_queue_summary()
        if self.pause_event.is_set():
            return
        while not self.shutting_down and not self.pause_event.is_set() and self.queue and len(self.active_jobs) < self._max_concurrent_jobs():
            queued = self.queue.pop(0)
            if len(queued) >= 9:
                svc, url, row, target_dir, flat_mode, q_label, preset, retry_cnt, disp = queued[:9]
            elif len(queued) >= 8:
                svc, url, row, target_dir, flat_mode, q_label, preset, retry_cnt = queued[:8]
                disp = url
            elif len(queued) >= 6:
                svc, url, row, target_dir, flat_mode, q_label = queued[:6]
                preset = self._rename_preset()
                retry_cnt = 0
                disp = url
            else:
                svc, url, row = queued[:3]
                root = self.choose_base()
                flat_mode = self._is_flat_download()
                preset = self._rename_preset()
                target_dir = make_download_batch_dir(root) if flat_mode else (root / svc)
                q_label = ''
                retry_cnt = 0
                disp = url

            threads = self._current_threads()
            ffmpeg_bin = executable('ffmpeg')
            spot_quality = str(self.spotify_quality.currentData() or 'm4a_raw')
            tidal_info = read_tidal_token_info()

            program = ''
            args: list[str] = []
            if svc == 'TIDAL' and tidal_info.get('connected'):
                pass  # Uses native in-process TIDAL engine
            elif svc in ('Bandcamp', 'SoundCloud', 'YouTube Music'):
                pass  # Uses native in-process yt-dlp engine
            else:
                bin_name = 'tiddl' if svc == 'TIDAL' else ('rip' if svc in ('Qobuz', 'Deezer') else 'spotdl')
                program = executable(bin_name) or (bin_name if svc in ('Spotify', 'TIDAL') else '')
                if not program:
                    self._status(row, f'Faltando {bin_name}')
                    self._log(f'ERRO: {bin_name} não encontrado.')
                    continue

            try:
                root = self.choose_base()
                target_dir = Path(target_dir)
                target_dir.mkdir(parents=True, exist_ok=True)
                staging_dir = (target_dir / f'.staging_{svc}_{row}') if flat_mode else target_dir
                staging_dir.mkdir(parents=True, exist_ok=True)

                if program:
                    if svc == 'TIDAL':
                        major = self.prepare_tiddl(root, program, music_dir=staging_dir, flat_mode=flat_mode, rename_preset=preset)
                        args = build_tiddl_download_args(url, str(self.quality.currentData()), staging_dir, major, threads=threads, flat_mode=flat_mode)
                    elif svc in ('Qobuz', 'Deezer'):
                        args = build_streamrip_download_args(url, staging_dir)
                    else:
                        args = build_spotdl_download_args(url, spot_quality, ffmpeg_bin, threads=threads, flat_mode=flat_mode, rename_preset=preset)

                cancel_ev = threading.Event()
                batch_meta = getattr(self, '_batch_payloads', {}).pop(row, None)
                hints_for_job: dict[str, dict] = dict(getattr(self, '_track_hints_map', {}))
                if batch_meta and batch_meta.get('tracks'):
                    for ht in batch_meta['tracks']:
                        tid_k = _tidal_track_id(ht)
                        if tid_k:
                            hints_for_job[tid_k] = ht
                elif url in self._preview_cache:
                    for ht in (self._preview_cache[url].get('tracks') or []):
                        tid_k = _tidal_track_id(ht)
                        if tid_k:
                            hints_for_job[tid_k] = ht
                cfg = {
                    'svc': svc,
                    'url': url,
                    'batch_urls': batch_meta.get('urls') if batch_meta else None,
                    'batch_tracks': batch_meta.get('tracks') if batch_meta else None,
                    'batch_title': batch_meta.get('title', '') if batch_meta else '',
                    'track_hints': hints_for_job,
                    'display_name': disp,
                    'target_dir': target_dir,
                    'staging_dir': staging_dir,
                    'started_at': time.time(),
                    'flat_mode': flat_mode,
                    'q_label': q_label,
                    'preset': preset,
                    'retry_cnt': retry_cnt,
                    'threads': threads,
                    'ffmpeg_bin': ffmpeg_bin,
                    'covers': self.covers.isChecked(),
                    'tidal_quality': str(self.quality.currentData()),
                    'spot_quality': spot_quality,
                    'tidal_token': tidal_info.get('token', ''),
                    'tidal_hires_token': tidal_info.get('hires_token', ''),
                    'tidal_uid': tidal_info.get('user_id', ''),
                    'tidal_cc': tidal_info.get('country_code', 'BR'),
                    'fallback_404': hasattr(self, 'fallback_404_chk') and self.fallback_404_chk.isChecked(),
                    'spotify_to_tidal': (spot_quality == 'tidal_flac') or (hasattr(self, 'spotify_to_tidal_chk') and self.spotify_to_tidal_chk.isChecked()),
                    'do_rg': hasattr(self, 'replaygain_chk') and self.replaygain_chk.isChecked(),
                    'do_lrc': hasattr(self, 'lrc_chk') and self.lrc_chk.isChecked(),
                    'do_compact': hasattr(self, 'compact_copy_chk') and self.compact_copy_chk.isChecked(),
                    'program': program,
                    'args': args,
                    'env': self.make_env_dict(svc),
                    'pause_event': self.pause_event,
                    'cancel_event': cancel_ev,
                    'log_queue': self._log_queue,
                    'progress_queue': self._progress_queue,
                    'done_queue': self._done_queue,
                }
                worker = NativeDownloadWorker(row, cfg, self)
                if hasattr(worker, 'finished'):
                    worker.finished.connect(lambda w=worker: (self._finishing_workers.discard(w), w.deleteLater()))
                self.active_jobs[row] = {'worker': worker, 'cancel': cancel_ev, 'svc': svc, 'url': url, 'disp': disp}
                worker.progress_sig.connect(self._on_worker_progress, Qt.QueuedConnection)
                worker.log_sig.connect(self._enqueue_log, Qt.QueuedConnection)
                worker.finished_sig.connect(self._on_worker_finished, Qt.QueuedConnection)
                self._status(row, 'Baixando...' if retry_cnt == 0 else f'Tentativa {retry_cnt + 1}...')
                self._update_queue_summary()
                self.progress.setRange(0, 100)
                self.bottom_progress.setRange(0, 100)
                self.bottom_title.setText(f'Baixando ({len(self.active_jobs)} ativo(s))...')
                self.bottom_sub.setText(str(target_dir))
                self.bottom_speed_pill.setText(f'{threads}x • {len(self.active_jobs)} paralelo(s)')
                self.right_track_title.setText(disp if disp != url else f'Baixando via {svc}')
                self.right_track_meta.setText(f'Qualidade: {q_label or "Padrão"}\nPasta: {target_dir.name}')
                self._log(f'\n▶ [{row + 1}] {svc}: {disp}\n  Pasta: {target_dir}')
                if tidal_info.get('lossless_16_blocked') and (svc == 'TIDAL' or cfg['spotify_to_tidal']):
                    self._log('⚠ Token TIDAL antigo (cid 13319): faixas 16-bit vêm M4A. Reconecte em "Configurar Token TIDAL" p/ destravar 100% FLAC!')
                worker.start()
            except Exception as exc:
                self._status(row, 'Falha')
                self._log(f'ERRO: {exc}')
                self.active_jobs.pop(row, None)

    def _on_worker_progress(self, row: int, d: dict):
        if row not in self.active_jobs:
            return
        # Throttle UI updates to max ~8 per second per job to prevent UI flooding
        now = time.monotonic()
        last_t = getattr(self, '_last_progress_t', {})
        if now - last_t.get(row, 0) < 0.125 and d.get('pct') not in (0, 100):
            return
        last_t[row] = now
        self._last_progress_t = last_t
        pct = d.get('pct')
        cur, tot = d.get('cur') or 0, d.get('total') or 0
        tr = str(d.get('track') or '')
        spd = str(d.get('speed') or '')
        title = str(d.get('title') or '')
        if title and tot > 1:
            self._set_row_name(row, f'{title} ({cur}/{tot})' if cur else title)
        elif tr:
            self._set_row_name(row, tr)
        if pct is not None:
            self.progress.setValue(pct)
            self.bottom_progress.setValue(pct)
            lbl = f'{cur}/{tot} ({pct}%)' if (cur and tot) else f'{pct}%'
            if spd:
                lbl += f' • {spd}'
            started = getattr(self, '_job_started_t', {})
            started.setdefault(row, now)
            self._job_started_t = started
            eta = ui_qol.format_eta(ui_qol.estimate_remaining_s(now - started[row], pct))
            if eta:
                lbl += f' • {eta}'
            self._status(row, lbl)
        elif spd:
            self._status(row, spd)
        job_svc = self.active_jobs[row]['svc']
        if spd or cur:
            st_msg = f'Baixando {job_svc}: {cur}/{tot} ({pct}%)' if (pct is not None and tot) else (f'Baixando {job_svc}: {tr}' if tr else f'Baixando {job_svc}...')
            if hasattr(self, 'right_track_title'):
                self.right_track_title.setText(st_msg[:72])
        has_track = bool(self.player.source().isValid() and self._current_play_track)
        if tr and not has_track:
            self.bottom_title.setText(f'{job_svc}: {tr}')

    def _on_worker_finished(self, row: int, res: dict):
        was_pre_cancelled = row in self._cancelling_jobs and row not in self.active_jobs
        getattr(self, '_job_started_t', {}).pop(row, None)
        job = self.active_jobs.pop(row, None) or self._cancelling_jobs.pop(row, None)
        if job and job.get('worker'):
            self._finishing_workers.add(job['worker'])

        exit_code = int(res.get('exit_code', 0))
        cancelled = bool(res.get('cancelled')) or was_pre_cancelled
        recent: list[Path] = res.get('files') or []
        failed_items: list[dict] = res.get('failed') or []
        audits: list[tuple] = res.get('audits') or []
        target_dir: Path = res['target_dir']
        svc: str = res['svc']
        url: str = res['url']
        title: str = str(res.get('title') or url)
        q_label: str = res.get('q_label') or ''
        flat_mode: bool = bool(res.get('flat_mode'))
        preset: str = res.get('preset') or 'flat_artist'
        retry_cnt: int = int(res.get('retry_cnt', 0))

        # Auto-retry only if not cancelled and failed completely with 0 files
        if not cancelled and exit_code != 0 and not recent and not failed_items and retry_cnt < 2 and not self.shutting_down:
            next_try = retry_cnt + 1
            self._status(row, f'Reagendado ({next_try}/2)...')
            self._log(f'  ↻ Reagendando tentativa {next_try}/2 em 2s...')
            self.queue.append((svc, url, row, target_dir, flat_mode, q_label, preset, next_try, title))
            QTimer.singleShot(2000, self._start_next)
            self._update_queue_summary()
            return

        if cancelled:
            status_txt = 'Cancelado'
        elif exit_code == 0 and not failed_items:
            status_txt = 'Concluído'
        elif recent:
            status_txt = f'Parcial ({len(recent)} ok, {len(failed_items)} falha)' if failed_items else f'Parcial ({len(recent)})'
        else:
            status_txt = f'Falha ({exit_code})'
        self._status(row, status_txt)
        if title and title != url:
            self._set_row_name(row, title)

        last_summary = q_label or 'Padrão'
        for f in recent:
            if '/track/' in url and len(recent) == 1:
                self.download_cache.put(f'{svc}:{url}', f)
        for t_title, fmt, qual, has_cov in audits:
            self._log(f'  ✓ {fmt}: {t_title} ({qual}, Capa: {has_cov})')
            last_summary = f'{fmt} • {qual} • Capa: {has_cov}'

        has_track = bool(self.player.source().isValid() and self._current_play_track)
        if recent:
            self.last_download_dir = target_dir
            self._lib_scan_sig = None
            self.open_last_btn.setEnabled(True)
            self.open_last_btn.setToolTip(str(target_dir))
            if audits:
                _, fmt, qual, has_cov = audits[-1]
                self.right_track_title.setText(f'{len(recent)} faixa(s) em {target_dir.name}')
                self.right_track_meta.setText(f'{svc} • {fmt} • Capa: {has_cov}\n{qual}\n{target_dir}')
            if not has_track:
                self.bottom_title.setText(f'Concluído ({len(recent)} faixas) → {target_dir.name}')
                self.bottom_sub.setText(str(target_dir))

        display_hist = title if title != url else (audits[0][0] if audits else Path(target_dir).name)
        append_download_history({
            'timestamp': datetime.now().strftime('%d/%m/%Y %H:%M:%S'),
            'source': svc,
            'title': display_hist,
            'url': url,
            'folder': str(target_dir),
            'tracks': len(recent),
            'quality': last_summary,
            'status': status_txt,
            'failed_urls': [x.get('url') for x in failed_items if x.get('url')],
        })
        self._history_dirty = True
        if not self.queue and not self.active_jobs:
            if self.stack.currentIndex() == TAB_HISTORY:
                self.refresh_history()
            self._refresh_deps()
        self._update_queue_summary()

        if not self.active_jobs:
            self.progress.setValue(100 if (recent and not cancelled) else 0)
            self.bottom_progress.setValue(100 if (recent and not cancelled) else 0)
            if not has_track:
                if cancelled:
                    self.bottom_title.setText('Download cancelado')
                elif exit_code != 0 and not recent:
                    self.bottom_title.setText(f'Falha no download ({status_txt})')
        self._start_next()
        if not self.active_jobs and not self.queue:
            QTimer.singleShot(800, self.refresh_library_index)

    def cancel(self):
        self.pause_event.clear()
        self._sync_pause_buttons()
        cleared_items = list(self.queue)
        cleared = len(cleared_items)
        self.queue.clear()
        for q_entry in cleared_items:
            if len(q_entry) >= 3:
                self._status(q_entry[2], 'Cancelado')
        for r in range(self.table.rowCount()):
            if r not in self.active_jobs and r not in self._cancelling_jobs:
                st_it = self.table.item(r, 3)
                if st_it and (st_it.text() in ('Na fila', 'Pausado') or st_it.text().startswith('Reagendado')):
                    st_it.setText('Cancelado')

        if self.active_jobs or cleared:
            n_active = len(self.active_jobs)
            self._log(f'✖ Cancelamento imediato ({n_active} ativa(s), {cleared} na fila removida(s))...')
            self.bottom_title.setText('Fila cancelada — pronta para novos links')
            self.progress.setValue(0)
            self.bottom_progress.setValue(0)
            for r, job in list(self.active_jobs.items()):
                job['cancel'].set()
                self._cancelling_jobs[r] = self.active_jobs.pop(r)
                self._status(r, 'Cancelando...')
                w = job.get('worker')
                if w is not None:
                    threading.Thread(target=w.abort_process_tree, daemon=True).start()
        elif self._cancelling_jobs:
            self._log('Cancelamento já em andamento (slot da fila já liberado para novos downloads).')
        else:
            self._log('Não há processo em execução.')
        self._update_queue_summary()

    def clear_queue_table(self):
        self.queue.clear()
        for r in range(self.table.rowCount()):
            if r not in self.active_jobs:
                st_it = self.table.item(r, 3)
                if st_it and st_it.text() in ('Na fila', 'Pausado'):
                    st_it.setText('Cancelado')
        if not self.active_jobs:
            self.table.setRowCount(0)
            self.progress.setValue(0)
        else:
            for r in range(self.table.rowCount()):
                if r not in self.active_jobs:
                    self.table.setRowHidden(r, True)
        self._update_queue_summary()

    def open_folder(self):
        try:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.choose_base())))
        except Exception as exc:
            QMessageBox.warning(self, APP, str(exc))

    def open_last_download_folder(self):
        try:
            target = self.last_download_dir if (self.last_download_dir and self.last_download_dir.exists()) else self.choose_base()
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
        except Exception as exc:
            QMessageBox.warning(self, APP, str(exc))

    def refresh_history(self):
        if not hasattr(self, 'history_table'):
            return
        rows = load_download_history()
        self.history_table.setUpdatesEnabled(False)
        try:
            self.history_table.setRowCount(0)
            for item in rows:
                r = self.history_table.rowCount()
                self.history_table.insertRow(r)
                folder = str(item.get('folder') or '')
                title = str(item.get('title') or item.get('url') or '')
                vals = [
                    str(item.get('timestamp') or ''),
                    str(item.get('source') or ''),
                    title,
                    Path(folder).name if folder else '',
                    str(item.get('tracks') or 0),
                    str(item.get('quality') or ''),
                    str(item.get('status') or ''),
                ]
                for c, v in enumerate(vals):
                    cell = QTableWidgetItem(v)
                    cell.setData(Qt.UserRole, item)
                    self.history_table.setItem(r, c, cell)
            self._apply_history_filter()
        finally:
            self.history_table.setUpdatesEnabled(True)
        self._history_dirty = False

    def _apply_history_filter(self):
        if not hasattr(self, 'history_table'):
            return
        q = self.hist_search.text().strip().lower() if hasattr(self, 'hist_search') else ''
        st_f = self.hist_status_filter.currentText() if hasattr(self, 'hist_status_filter') else 'Todos'
        for r in range(self.history_table.rowCount()):
            row_txt = ' '.join((self.history_table.item(r, c).text() if self.history_table.item(r, c) else '') for c in range(7)).lower()
            st_txt = (self.history_table.item(r, 6).text() if self.history_table.item(r, 6) else '')
            hide_q = bool(q and q not in row_txt)
            hide_st = (st_f == 'Concluído' and st_txt != 'Concluído') or (st_f == 'Parcial / Falha' and st_txt == 'Concluído')
            self.history_table.setRowHidden(r, hide_q or hide_st)

    def _retry_selected_history_failures(self):
        it = self._selected_history_item()
        if not it:
            QMessageBox.information(self, APP, 'Selecione um item do histórico para rebaixar falhas.')
            return
        failed = it.get('failed_urls') or ([it.get('url')] if it.get('url') else [])
        if not failed:
            QMessageBox.information(self, APP, 'Não há links com falha registrados nesse item.')
            return
        self.links.setPlainText('\n'.join(failed))
        self._switch(TAB_DOWNLOADS)
        self.add_jobs()

    def _selected_history_item(self) -> dict | None:
        r = self.history_table.currentRow()
        if r < 0:
            return None
        it = self.history_table.item(r, 0)
        return it.data(Qt.UserRole) if it else None

    def _open_selected_history_folder(self):
        it = self._selected_history_item()
        if not it or not it.get('folder'):
            QMessageBox.information(self, APP, 'Selecione um item do histórico.')
            return
        p = Path(it['folder'])
        if not p.exists():
            QMessageBox.warning(self, APP, f'Pasta não encontrada:\n{p}')
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))

    def _view_selected_history_tracks(self):
        it = self._selected_history_item()
        if not it or not it.get('folder'):
            return
        folder = str(it['folder'])
        self._switch(TAB_LIBRARY)
        idx = self.lib_folder_combo.findData(folder)
        if idx >= 0:
            self.lib_folder_combo.setCurrentIndex(idx)
        else:
            self.scan_library()

    def _clear_history_clicked(self):
        clear_download_history()
        self.refresh_history()

    def _refresh_library_folder_combo(self):
        if not hasattr(self, 'lib_folder_combo'):
            return
        prev = self.lib_folder_combo.currentData()
        self.lib_folder_combo.blockSignals(True)
        self.lib_folder_combo.clear()
        self.lib_folder_combo.addItem(f'Todas as músicas ({self.base.name})', str(self.base))
        if self.base.exists():
            batches = sorted(
                (p for p in self.base.iterdir() if p.is_dir() and p.name.startswith('DOWNLOAD FEITO ')),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for b in batches:
                self.lib_folder_combo.addItem(b.name, str(b))
        idx = self.lib_folder_combo.findData(prev)
        if idx >= 0:
            self.lib_folder_combo.setCurrentIndex(idx)
        elif self.lib_folder_combo.count() > 1 and self.last_download_dir:
            last_idx = self.lib_folder_combo.findData(str(self.last_download_dir))
            if last_idx >= 0:
                self.lib_folder_combo.setCurrentIndex(last_idx)
        self.lib_folder_combo.blockSignals(False)

    @staticmethod
    def _folder_quick_sig(target: Path) -> tuple:
        if not target.exists():
            return (str(target), 0, 0)
        cnt = 0
        max_ns = 0
        try:
            max_ns = int(target.stat().st_mtime_ns)
            with os.scandir(target) as it:
                for ent in it:
                    cnt += 1
                    try:
                        st = ent.stat()
                        if st.st_mtime_ns > max_ns:
                            max_ns = st.st_mtime_ns
                    except OSError:
                        pass
        except OSError:
            pass
        return (str(target), cnt, max_ns)

    def scan_library(self, force: bool = False):
        if not hasattr(self, 'lib_table'):
            return
        t0 = time.perf_counter()
        folder_str = self.lib_folder_combo.currentData() if hasattr(self, 'lib_folder_combo') else str(self.base)
        target = Path(folder_str or str(self.base))
        if not target.exists():
            self.scan_rows.clear()
            self.lib_table.setRowCount(0)
            self._lib_scan_sig = None
            self.lib_summary.setText('Pasta ainda não existe.')
            return
        sig = self._folder_quick_sig(target)
        if not force and getattr(self, '_lib_scan_sig', None) == sig and self.lib_table.rowCount() > 0:
            log_perf('LIB_SCAN', folder=f'"{target.name}"', count=len(self.scan_rows), cached=1, ms=int((time.perf_counter() - t0) * 1000))
            return
        if not force and self._lib_scan_running:
            return
        self._lib_scan_running = True
        self._lib_scan_gen += 1
        gen = self._lib_scan_gen
        self.lib_summary.setText(f'Lendo músicas de {target.name}...')

        def task():
            t_scan0 = time.perf_counter()
            files = sorted(
                (p for p in target.rglob('*') if p.is_file() and p.suffix.lower() in AUDIO_DOWNLOAD_EXTS and not p.name.startswith('.')),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            rows_data: list[tuple[str, str, str, str, str, str, str]] = []
            thumbs: dict[int, QImage] = {}
            known: list[dict] = []
            flac_count = 0
            cov_count = 0
            for idx, p in enumerate(files[:5000]):
                p_key = str(p)
                try:
                    st = p.stat()
                    f_size, f_mtime = int(st.st_size), int(st.st_mtime_ns)
                except OSError:
                    f_size, f_mtime = 0, 0
                cached_entry = _FILE_AUDIT_CACHE.get(p_key)
                if cached_entry is not None and cached_entry[0] == f_size and cached_entry[1] == f_mtime:
                    row_tuple, thumb_cached = cached_entry[2], cached_entry[3]
                    title, art, fmt, qual, cov, size_mb, _ = row_tuple
                else:
                    try:
                        title, fmt, qual, cov = flac_audit(p)
                    except Exception:
                        title, fmt, qual, cov = p.stem, p.suffix[1:].upper(), 'Não lido', 'Não'
                    art, _ = track_artist_album(p)
                    size_mb = f'{f_size / (1024 * 1024):.1f} MB' if f_size else '—'
                    row_tuple = (title, art, fmt, qual, cov, size_mb, p_key)
                    thumb_cached = None
                    if idx < 120 and cov == 'Sim':
                        try:
                            cbytes = extract_embedded_cover_bytes(p)
                            if cbytes:
                                img = QImage.fromData(cbytes)
                                if not img.isNull():
                                    thumb_cached = img.scaled(34, 34, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
                        except Exception:
                            pass
                    if f_size > 0 and len(_FILE_AUDIT_CACHE) < 6000:
                        _FILE_AUDIT_CACHE[p_key] = (f_size, f_mtime, row_tuple, thumb_cached)
                if fmt == 'FLAC':
                    flac_count += 1
                if cov == 'Sim':
                    cov_count += 1
                rows_data.append(row_tuple)
                known.append({'title': str(title), 'artist': str(art)})
                if idx < 120 and thumb_cached is not None:
                    thumbs[idx] = thumb_cached
            scan_ms = int((time.perf_counter() - t_scan0) * 1000)
            return sig, rows_data, thumbs, known, flac_count, cov_count, scan_ms

        def done(res, err):
            if gen != self._lib_scan_gen:
                return
            self._lib_scan_running = False
            if err or not res:
                return
            done_sig, rows_data, thumbs, known, flac_count, cov_count, scan_ms = res
            t_ui0 = time.perf_counter()
            self.scan_rows = rows_data
            if known:
                self._known_local_cache = known
            self._lib_scan_sig = done_sig
            self.lib_table.blockSignals(True)
            self.lib_table.setUpdatesEnabled(False)
            try:
                self.lib_table.setRowCount(0)
                self.lib_table.setRowCount(len(rows_data))
                for r, (title, art, fmt, qual, cov, size_mb, p_str) in enumerate(rows_data):
                    thumb_img = thumbs.get(r)
                    for c, val in enumerate([title, art or '—', fmt, qual, '—', cov, size_mb]):
                        item = QTableWidgetItem(val)
                        item.setData(Qt.UserRole, p_str)
                        if c == 0 and thumb_img is not None:
                            item.setIcon(QIcon(QPixmap.fromImage(thumb_img)))
                        self.lib_table.setItem(r, c, item)
            finally:
                self.lib_table.setUpdatesEnabled(True)
                self.lib_table.blockSignals(False)
            self.lib_summary.setText(f'{len(self.scan_rows)} música(s) em {target.name}  •  {flac_count} FLAC  •  {cov_count} com capa (duplo clique toca no Poweramp Skin)')
            if self.lib_table.rowCount() > 0 and self.lib_table.currentRow() < 0:
                self.lib_table.blockSignals(True)
                self.lib_table.selectRow(0)
                self.lib_table.blockSignals(False)
                if not self._current_play_track:
                    self._on_library_selection_changed()
            ui_ms = int((time.perf_counter() - t_ui0) * 1000)
            log_perf('LIB_SCAN', folder=f'"{target.name}"', count=len(rows_data), cached=0, bg_ms=scan_ms, ui_ms=ui_ms)
            self._apply_library_filters()

        self._run_bg(task, done)

    def run_library_health_check(self):
        """Analisa a pasta da biblioteca em segundo plano e oferece quarentena segura (sem apagar)."""
        folder_str = self.lib_folder_combo.currentData() if hasattr(self, 'lib_folder_combo') else str(self.base)
        target = Path(folder_str or str(self.base))
        if not target.is_dir():
            QMessageBox.information(self, APP, 'A pasta da biblioteca ainda não existe.')
            return
        if getattr(self, '_lib_health_running', False):
            return
        self._lib_health_running = True
        _set_busy(getattr(self, 'lib_health_btn', None), True, 'Verificando...')
        self.lib_summary.setText(f'Verificando a biblioteca em {target.name}...')
        cache = getattr(self, 'download_cache', None)
        cache_snapshot = dict(cache.data) if cache is not None else {}

        def task():
            t0 = time.perf_counter()
            rep = analyze_library(target, cache_snapshot)
            log_perf('LIB_HEALTH', folder=f'"{target.name}"', scanned=rep.scanned, dup_groups=len(rep.duplicates),
                     problems=len(rep.problems), orphans=len(rep.orphan_cache_keys),
                     ms=int((time.perf_counter() - t0) * 1000))
            return rep

        def done(rep, err):
            self._lib_health_running = False
            _set_busy(getattr(self, 'lib_health_btn', None), False)
            if err or rep is None:
                self.lib_summary.setText(f'Falha ao verificar a biblioteca: {err}')
                return
            self._show_library_health_report(rep)

        self._run_bg(task, done)

    def _show_library_health_report(self, rep):
        self.lib_summary.setText(rep.summary())
        pruned = 0
        cache = getattr(self, 'download_cache', None)
        if rep.orphan_cache_keys and cache is not None:
            try:
                pruned = cache.prune_missing()
            except Exception:
                pruned = 0
        dlg = QDialog(self)
        dlg.setWindowTitle('Saúde da Biblioteca')
        dlg.resize(860, 560)
        lay = QVBoxLayout(dlg)
        head = QLabel(rep.summary() + (f'\n{pruned} registro(s) órfão(s) removido(s) do cache anti-duplicata.' if pruned else ''))
        head.setWordWrap(True)
        lay.addWidget(head)
        txt = QPlainTextEdit()
        txt.setReadOnly(True)
        txt.setPlainText(rep.to_text())
        lay.addWidget(txt, stretch=1)
        movable = [x.path for g in rep.duplicates for x in g.extras] + [p for p, _ in rep.problems]
        row = QHBoxLayout()
        row.addStretch()
        if movable:
            mv = ZButton(f'Mover {len(movable)} arquivo(s) para revisão')
            mv.setObjectName('primary')

            def do_move():
                ans = QMessageBox.question(
                    dlg, APP,
                    f'Mover {len(movable)} arquivo(s) para a pasta "_Revisar (Zero Music)" dentro da biblioteca?\n\n'
                    'Nada será apagado. Você pode conferir e excluir manualmente depois.')
                if ans != QMessageBox.Yes:
                    return
                moved, failed = quarantine_files(movable, rep.root)
                msg = f'{len(moved)} arquivo(s) movido(s) para revisão.'
                if failed:
                    msg += f'\n{len(failed)} não puderam ser movidos (em uso ou sem permissão).'
                self._log('🧹 ' + msg.replace('\n', ' '))
                QMessageBox.information(dlg, APP, msg)
                mv.setEnabled(False)
                self.scan_library(force=True)

            mv.clicked.connect(do_move)
            row.addWidget(mv)
        close = ZButton('Fechar')
        close.clicked.connect(dlg.accept)
        row.addWidget(close)
        lay.addLayout(row)
        dlg.exec()

    def _export_library_m3u8(self):
        if not self.scan_rows:
            QMessageBox.information(self, APP, 'Nenhuma música listada para exportar playlist Poweramp (.m3u8).')
            return
        folder_str = self.lib_folder_combo.currentData() if hasattr(self, 'lib_folder_combo') else str(self.base)
        target = Path(folder_str or str(self.base))
        files = [Path(r[6]) for r in self.scan_rows if Path(r[6]).is_file()]
        if not files:
            return
        out = write_poweramp_m3u8(files, target.name, target)
        self.lib_summary.setText(f'Playlist Poweramp salva: {out.name} ({len(files)} faixas)')
        QMessageBox.information(self, APP, f'Playlist Poweramp criada com {len(files)} faixa(s):\n{out}')

    def run_spectral_audit(self):
        if not self.scan_rows:
            QMessageBox.information(self, APP, 'Nenhuma música listada para auditar.')
            return
        ffmpeg_bin = executable('ffmpeg')
        paths = [Path(row[6]) for row in self.scan_rows[:80]]
        self.lib_summary.setText('Analisando espectro real (anti-FLAC falso)...')

        def task():
            results = []
            for idx, p in enumerate(paths):
                try:
                    info = spectral_lossless_check(p, ffmpeg_bin=ffmpeg_bin)
                    results.append((idx, info['verdict']))
                except Exception:
                    results.append((idx, 'Erro'))
            return results

        def done(res, err):
            if err or not res:
                self.lib_summary.setText('Falha na análise espectral: ' + str(err))
                return
            upscales = 0
            for idx, verdict in res:
                if idx < self.lib_table.rowCount():
                    self.lib_table.item(idx, 4).setText(verdict)
                if 'Upscale' in verdict:
                    upscales += 1
            self.lib_summary.setText(f'Auditoria espectral concluída em {len(res)} faixa(s) • Suspeitas de upscale: {upscales}')

        self._run_bg(task, done)

    def export_compact_for_phone(self):
        if not self.scan_rows:
            QMessageBox.information(self, APP, 'Nenhuma música listada para compactar.')
            return
        ffmpeg_bin = executable('ffmpeg')
        if not ffmpeg_bin:
            QMessageBox.warning(self, APP, 'FFmpeg necessário para compactar para celular.')
            return
        dest = QFileDialog.getExistingDirectory(self, 'Escolher pasta de saída (Opus 160k)', str(self.base))
        if not dest:
            return
        files = [Path(r[6]) for r in self.scan_rows]
        self.lib_summary.setText(f'Compactando {len(files)} faixa(s) para Opus 160 kbps...')

        def task():
            return export_compact_copy(files, Path(dest), codec='opus', bitrate='160k', ffmpeg_bin=ffmpeg_bin)

        def done(res, err):
            if err:
                QMessageBox.warning(self, APP, str(err))
                return
            self.lib_summary.setText(f'{len(res or [])} música(s) compactada(s) em: {dest}')
            QMessageBox.information(self, APP, f'{len(res or [])} arquivo(s) Opus 160k salvo(s) em:\n{dest}')

        self._run_bg(task, done)

    def _all_known_local_tracks(self) -> list[dict]:
        """Collect track artist/title pairs already downloaded to exclude from recommendations."""
        if getattr(self, '_known_local_cache', None):
            return list(self._known_local_cache)
        known: list[dict] = []
        for row in list(self.scan_rows):
            known.append({'title': str(row[0]), 'artist': str(row[1])})
        if known:
            self._known_local_cache = list(known)
            return known
        try:
            root = self.choose_base()
            if root.exists():
                cnt = 0
                for p in root.rglob('*'):
                    if not p.is_file() or p.suffix.lower() not in AUDIO_DOWNLOAD_EXTS or p.name.startswith('.'):
                        continue
                    stem = p.stem
                    stem = re.sub(r'^\d{1,3}\s*[-–.]\s*', '', stem)
                    stem = re.sub(r'\s*\(\d{5,}\)$', '', stem).strip()
                    if ' - ' in stem:
                        art, tr_t = stem.split(' - ', 1)
                    else:
                        art, tr_t = '', stem
                    known.append({'title': tr_t.strip(), 'artist': art.strip()})
                    cnt += 1
                    if cnt >= 2500:
                        break
        except Exception:
            pass
        if known:
            self._known_local_cache = list(known)
        return known

    def _all_known_exclude_tracks(self, extra: list[dict] | None = None) -> list[dict]:
        out = self._all_known_local_tracks()
        for cached in list(self._preview_cache.values()):
            out.extend(cached.get('tracks') or [])
        if extra:
            out.extend(extra)
        return out

    def _maybe_offer_similar_tracks(self, valid_items: list, batch_dir: Path | None, flat_mode: bool, preset: str, q_label: str):
        """Fetch zero-duplicate curated TIDAL tracks asynchronously so queuing never freezes UI."""
        tinfo = read_tidal_token_info()
        if not tinfo.get('connected'):
            return
        tok, cc = tinfo.get('token', ''), tinfo.get('country_code', 'BR')
        preview_snap = dict(self._preview_cache)
        explore_snap: list[dict] = []
        if hasattr(self, 'explore_table'):
            for r in range(self.explore_table.rowCount()):
                it = self.explore_table.item(r, 0)
                if it:
                    tr = it.data(Qt.UserRole)
                    if isinstance(tr, dict):
                        explore_snap.append(tr)

        def task_sim_offer():
            all_source_tracks: list[dict] = []
            new_cached: dict[str, dict] = {}
            for _svc, data, _disp, meta in valid_items:
                if meta and meta.get('tracks'):
                    all_source_tracks.extend(meta['tracks'])
                elif data in preview_snap and preview_snap[data].get('tracks'):
                    all_source_tracks.extend(preview_snap[data]['tracks'])
                elif '/playlist/' in data or '/album/' in data:
                    try:
                        prev = fetch_playlist_preview(data, tidal_token=tok, country_code=cc)
                        tr_list = prev.get('tracks') or []
                        if tr_list:
                            new_cached[data] = {'title': prev.get('title', ''), 'tracks': list(tr_list)}
                            all_source_tracks.extend(tr_list)
                    except Exception:
                        pass
                if meta and meta.get('urls'):
                    all_source_tracks.extend({'url': u, 'title': u} for u in meta['urls'])
                elif '/track/' in data:
                    all_source_tracks.append({'url': data, 'title': data})
            if not all_source_tracks:
                return [], new_cached
            step = max(1, len(all_source_tracks) // 10)
            seeds = all_source_tracks[::step][:10]
            extra_exclude = self._all_known_exclude_tracks(extra=all_source_tracks + explore_snap)
            try:
                suggestions = fetch_similar_tracks_for_seeds(
                    seeds, tok, country_code=cc, limit=20, extra_exclude_tracks=extra_exclude
                )
            except Exception:
                suggestions = []
            return suggestions, new_cached

        def done_sim_offer(res, err):
            if err or not res or self.shutting_down:
                return
            suggestions, new_cached = res
            if new_cached:
                self._preview_cache.update(new_cached)
            if not suggestions:
                return
            dlg = SimilarTracksDialog(self, suggestions)
            if dlg.exec() == QDialog.Accepted and dlg.selected_tracks:
                sel_urls = [str(t['url']) for t in dlg.selected_tracks if t.get('url')]
                if sel_urls:
                    root = self.choose_base()
                    target_dir = batch_dir if batch_dir is not None else (root / 'TIDAL')
                    row = self.table.rowCount()
                    disp = f'✨ Curadoria TIDAL ({len(sel_urls)} faixas)'
                    self.table.insertRow(row)
                    for col, value in enumerate(['TIDAL', disp, q_label, 'Na fila']):
                        self.table.setItem(row, col, QTableWidgetItem(value))
                    self._batch_payloads[row] = {'urls': sel_urls, 'title': 'Curadoria TIDAL'}
                    self.queue.append(('TIDAL', sel_urls[0], row, target_dir, flat_mode, q_label, preset, 0, disp))
                    self._update_queue_summary()
                    self._start_next()

        self._run_bg(task_sim_offer, done_sim_offer)

    def _load_thumb_async(self, url: str, on_pixmap):
        if not url:
            return
        cached = self._thumb_cache.get(url)
        if cached is not None and not cached.isNull():
            try:
                on_pixmap(cached)
            except Exception:
                pass
            return
        waiters = self._thumb_waiters.setdefault(url, [])
        waiters.append(on_pixmap)
        if url in self._thumb_pending or self.shutting_down:
            return
        self._thumb_pending.add(url)

        def fetch_thumb(u: str = url):
            try:
                r = _get_pooled_session().get(u, timeout=6)
                if r.status_code != 200 or not r.content:
                    self._thumbReady.emit(u, None)
                    return
                img = QImage.fromData(r.content)
                self._thumbReady.emit(u, None if img.isNull() else img)
            except Exception:
                try:
                    self._thumbReady.emit(u, None)
                except RuntimeError:
                    pass

        self._thumb_pool.submit(fetch_thumb)

    def _on_thumb_ready(self, url: str, img):
        self._thumb_pending.discard(url)
        waiters = self._thumb_waiters.pop(url, [])
        if self.shutting_down or img is None:
            return
        pix = QPixmap.fromImage(img)
        if pix.isNull():
            return
        if len(self._thumb_cache) >= 240:
            self._thumb_cache.clear()
        self._thumb_cache[url] = pix
        for cb in waiters:
            try:
                cb(pix)
            except Exception:
                pass

    def _load_sidebar_tidal_playlists(self):
        if not hasattr(self, 'sidebar_playlists_list'):
            return
        info = read_tidal_token_info()
        tok, uid, cc = info.get('token', ''), info.get('user_id', ''), info.get('country_code', 'BR')
        if not tok or not uid:
            self.sidebar_playlists_list.clear()
            return

        def task():
            return fetch_tidal_user_playlists(tok, uid, cc)

        def done(pls, err):
            if err or pls is None:
                return
            self.sidebar_playlists_list.clear()
            for pl in pls:
                it = QListWidgetItem(f'{pl["title"]}\n{pl["tracks_count"]} itens')
                it.setData(Qt.UserRole, pl)
                self.sidebar_playlists_list.addItem(it)
                cov = str(pl.get('cover_url') or '')
                if cov:
                    self._load_thumb_async(
                        cov,
                        lambda pix, item_ref=it: item_ref.setIcon(
                            QIcon(pix.scaled(36, 36, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))
                        ),
                    )

        self._run_bg(task, done)

    def _open_playlist_payload(self, pl: dict, auto_play: bool = False):
        if not pl or not pl.get('url'):
            return
        self._switch(TAB_EXPLORE)
        if hasattr(self, 'explore_mixes_list') and not auto_play:
            self.explore_mixes_list.setVisible(False)
        self.explore_hero_badge.setText('PLAYLIST TIDAL')
        self.explore_hero_title.setText(str(pl.get('title') or 'Playlist TIDAL'))
        self.explore_status_lbl.setText(f'Carregando playlist "{pl["title"]}" do TIDAL...')
        if pl.get('cover_url'):
            self._load_thumb_async(
                str(pl['cover_url']),
                lambda pix: self.explore_hero_cover.setPixmap(pix.scaled(104, 104, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)),
            )
        info = read_tidal_token_info()
        tok, cc = info.get('token', ''), info.get('country_code', 'BR')

        def task():
            return fetch_playlist_preview(pl['url'], tidal_token=tok, country_code=cc)

        def done(data, err):
            if err or not data:
                self.explore_status_lbl.setText('Erro ao carregar playlist: ' + str(err))
                return
            tracks = data.get('tracks') or []
            if tracks:
                self._preview_cache[pl['url']] = {'title': pl['title'], 'tracks': list(tracks)}
            cov = str(data.get('cover_url') or pl.get('cover_url') or '')
            self._populate_explore_table(tracks, hero_title=pl['title'], hero_badge='PLAYLIST TIDAL', cover_url=cov)
            self.explore_status_lbl.setText(f'{len(tracks)} faixa(s) online em "{pl["title"]}" • Duplo clique reproduz ou clique em Baixar')
            if auto_play and tracks:
                self.explore_play_all()

        self._run_bg(task, done)

    def _on_sidebar_playlist_clicked(self, item: QListWidgetItem):
        pl = item.data(Qt.UserRole) or {}
        self._open_playlist_payload(pl, auto_play=False)

    def _queue_mix_card(self, pl: dict):
        u = str((pl or {}).get('url') or '').strip()
        if not u:
            return
        self._queued_display_names = {u: str(pl.get('title') or u)}
        existing = self.links.toPlainText().strip()
        self.links.setPlainText(f'{existing}\n{u}'.strip() if existing else u)
        self._switch(TAB_DOWNLOADS)
        self.add_jobs()

    def _populate_explore_table(self, tracks: list[dict], hero_title: str = '', hero_badge: str = '', cover_url: str = ''):
        if not hasattr(self, 'explore_table'):
            return
        if not str(hero_badge).startswith('RÁDIO'):
            self._radio_station = None
        if hero_title and hasattr(self, 'explore_hero_title'):
            self.explore_hero_title.setText(hero_title)
        if hero_badge and hasattr(self, 'explore_hero_badge'):
            self.explore_hero_badge.setText(hero_badge)
        first_cov = cover_url or next((str(t.get('cover_url') or '') for t in tracks if t.get('cover_url')), '')
        if first_cov and hasattr(self, 'explore_hero_cover'):
            self._load_thumb_async(
                first_cov,
                lambda pix: self.explore_hero_cover.setPixmap(pix.scaled(104, 104, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)),
            )
        self.explore_table.setUpdatesEnabled(False)
        try:
            self.explore_table.setRowCount(0)
            for idx, tr in enumerate(tracks, start=1):
                r = self.explore_table.rowCount()
                self.explore_table.insertRow(r)
                chk = QTableWidgetItem(f'{idx:02d}')
                chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                chk.setCheckState(Qt.Checked)
                chk.setData(Qt.UserRole, tr)
                self.explore_table.setItem(r, 0, chk)
                self.explore_table.setItem(r, 1, QTableWidgetItem(str(tr.get('title') or '')))
                self.explore_table.setItem(r, 2, QTableWidgetItem(str(tr.get('artist') or '')))
                self.explore_table.setItem(r, 3, QTableWidgetItem(str(tr.get('album') or '')))
                q_raw = str(tr.get('quality') or 'LOSSLESS')
                q_disp = '24-bit Hi-Res' if 'HI_RES' in q_raw.upper() else ('16-bit FLAC' if 'LOSSLESS' in q_raw.upper() else q_raw)
                self.explore_table.setItem(r, 4, QTableWidgetItem(q_disp))
                cov_u = str(tr.get('cover_url') or '')
                if cov_u and r < 120:
                    self._load_thumb_async(
                        cov_u,
                        lambda pix, item_ref=chk: item_ref.setIcon(
                            QIcon(pix.scaled(36, 36, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))
                        ),
                    )
        finally:
            self.explore_table.setUpdatesEnabled(True)

    def _populate_explore_mixes(self, mixes_and_pls: list[dict]):
        if not hasattr(self, 'explore_mixes_list'):
            return
        self.explore_mixes_list.clear()
        if not mixes_and_pls:
            self.explore_mixes_list.setVisible(False)
            return
        for item in mixes_and_pls[:18]:
            it = QListWidgetItem()
            it.setSizeHint(QSize(166, 178))
            it.setData(Qt.UserRole, item)
            self.explore_mixes_list.addItem(it)
            card = AnimatedMixCard(item, self.explore_mixes_list)
            card.cardClicked.connect(lambda d: self._open_playlist_payload(d, auto_play=False))
            card.playRequested.connect(lambda d: self._open_playlist_payload(d, auto_play=True))
            card.downloadRequested.connect(lambda d: self._queue_mix_card(d))
            self.explore_mixes_list.setItemWidget(it, card)
            cov = str(item.get('cover_url') or '')
            if cov:
                self._load_thumb_async(
                    cov,
                    lambda pix, c_ref=card: c_ref.set_cover_pixmap(pix),
                )
        self.explore_mixes_list.setVisible(True)

    def _on_explore_mix_clicked(self, item: QListWidgetItem):
        pl = item.data(Qt.UserRole) or {}
        self._open_playlist_payload(pl, auto_play=False)

    def explore_load_home(self):
        info = read_tidal_token_info()
        tok, cc = info.get('token', ''), info.get('country_code', 'BR')
        if not tok:
            self.explore_status_lbl.setText('Conecte seu Token TIDAL para carregar Seu Início, My Mix e Lançamentos.')
            return
        self.explore_hero_badge.setText('TIDAL HOME • PERSONALIZADO')
        self.explore_hero_title.setText('Meu TIDAL & Mixes Recomendados')
        self.explore_status_lbl.setText('Carregando mixes e recomendações da sua conta TIDAL...')

        def task():
            return fetch_tidal_page_feed('pages/home', tok, country_code=cc)

        def done(feed, err):
            if err or not feed:
                self.explore_status_lbl.setText('Erro ao carregar início TIDAL: ' + str(err))
                return
            shelf = list(feed.get('mixes') or []) + list(feed.get('playlists') or [])
            self._populate_explore_mixes(shelf)
            tracks = list(feed.get('tracks') or [])
            if tracks:
                self._populate_explore_table(tracks, hero_title='Destaques do Seu TIDAL', hero_badge='TIDAL HOME')
                self.explore_status_lbl.setText(f'{len(shelf)} mixes/playlists e {len(tracks)} faixas carregadas • Duplo clique para tocar')
            elif shelf:
                self.explore_status_lbl.setText(f'{len(shelf)} mixes/playlists personalizadas carregadas — clique em um card acima!')

        self._run_bg(task, done)

    def explore_load_curated(self, category: str, title_disp: str):
        info = read_tidal_token_info()
        tok, cc = info.get('token', ''), info.get('country_code', 'BR')
        if not tok:
            QMessageBox.information(self, APP, 'Conecte seu Token TIDAL primeiro para gerar playlists de curadoria.')
            return
        self.explore_hero_badge.setText('CURADORIA INTELIGENTE • ZERO DUPLICADAS')
        self.explore_hero_title.setText(title_disp)
        self.explore_status_lbl.setText(f'Montando "{title_disp}" filtrando músicas que você já tem...')

        def task():
            exclude_all = self._all_known_exclude_tracks()
            return fetch_curated_discovery_playlist(category, tok, country_code=cc, exclude_tracks=exclude_all, limit=35)

        def done(res, err):
            if err or not res:
                self.explore_status_lbl.setText('Erro na curadoria: ' + str(err))
                return
            mixes = list(res.get('mixes') or []) + list(res.get('playlists') or [])
            self._populate_explore_mixes(mixes)
            tracks = list(res.get('tracks') or [])
            self._populate_explore_table(tracks, hero_title=title_disp, hero_badge='CURADORIA SEM REPETIÇÕES')
            skipped = int(res.get('filtered_out') or 0)
            self.explore_status_lbl.setText(
                f'✨ {len(tracks)} faixas novas para você em "{title_disp}" ({skipped} já existentes removidas).'
            )

        self._run_bg(task, done)

    def _explore_toggle_all_checked(self):
        if not hasattr(self, 'explore_table') or self.explore_table.rowCount() == 0:
            return
        any_unchecked = any(
            self.explore_table.item(r, 0) and self.explore_table.item(r, 0).checkState() != Qt.Checked
            for r in range(self.explore_table.rowCount())
        )
        state = Qt.Checked if any_unchecked else Qt.Unchecked
        for r in range(self.explore_table.rowCount()):
            it = self.explore_table.item(r, 0)
            if it:
                it.setCheckState(state)

    def explore_search_tidal(self):
        q = self.explore_search_input.text().strip()
        if not q:
            return
        info = read_tidal_token_info()
        tok, cc = info.get('token', ''), info.get('country_code', 'BR')
        if not tok:
            QMessageBox.information(self, APP, 'Conecte seu Token TIDAL primeiro para buscar e ouvir online.')
            return
        if hasattr(self, 'explore_mixes_list'):
            self.explore_mixes_list.setVisible(False)
        self.explore_hero_badge.setText('BUSCA ONLINE TIDAL')
        self.explore_hero_title.setText(f'Resultados: {q}')
        self.explore_status_lbl.setText(f'Buscando "{q}" no TIDAL...')

        def task():
            items = search_tidal_v2_tracks(q, tok, country_code=cc, limit=30, timeout=8)
            out = []
            for idx, tr in enumerate(items, start=1):
                tid = tr.get('id')
                if not tid:
                    continue
                art_n = str((tr.get('artist') or {}).get('name') or '')
                if not art_n and tr.get('artists'):
                    art_n = ', '.join(str(a.get('name') or '') for a in tr['artists'] if a.get('name'))
                alb = tr.get('album') or {}
                cov_id = str(alb.get('cover') or '')
                cov_u = f'https://resources.tidal.com/images/{cov_id.replace("-", "/")}/160x160.jpg' if cov_id else ''
                out.append({
                    'index': idx,
                    'id': str(tid),
                    'title': str(tr.get('title') or ''),
                    'artist': art_n,
                    'album': str(alb.get('title') or ''),
                    'cover_url': cov_u,
                    'duration_s': int(tr.get('duration') or 0),
                    'quality': str(tr.get('audioQuality') or 'LOSSLESS'),
                    'url': f'https://tidal.com/track/{tid}',
                })
            return out

        def done(tracks, err):
            if err or tracks is None:
                self.explore_status_lbl.setText('Erro na busca TIDAL: ' + str(err))
                return
            self._populate_explore_table(tracks, hero_title=f'Busca: {q}', hero_badge='BUSCA ONLINE TIDAL')
            self.explore_status_lbl.setText(f'{len(tracks)} faixa(s) encontradas no TIDAL para "{q}"')

        self._run_bg(task, done)

    def _play_explore_row(self, r: int):
        if r < 0 or r >= self.explore_table.rowCount():
            return
        self.explore_table.selectRow(r)
        it = self.explore_table.item(r, 0)
        tr = (it.data(Qt.UserRole) or {}) if it else {}
        local_p = str(tr.get('local_path') or '')
        if local_p and Path(local_p).is_file():
            # Já está na biblioteca: toca o arquivo local (qualidade real, sem rede)
            self._stream_req_id += 1
            self._play_local_file(Path(local_p), title=str(tr.get('title') or ''), artist=str(tr.get('artist') or ''))
            self._play_source = 'explore'
            return
        u = str(tr.get('url') or '')
        tid = u.rstrip('/').split('/')[-1].split('?')[0]
        if not tid.isdigit():
            return
        info = read_tidal_token_info()
        tok, cc = info.get('token', ''), info.get('country_code', 'BR')
        if not tok:
            return
        self._play_source = 'explore'
        self._current_play_track = dict(tr)
        self._lyrics_loaded_track_key = ''
        self._stream_req_id += 1
        req_id = self._stream_req_id
        title_only = str(tr.get('title') or tid)
        artist_only = str(tr.get('artist') or '')
        title_disp = f'{artist_only} - {title_only}'.strip(' -')
        self.explore_status_lbl.setText(f'Conectando stream online: {title_disp}...')

        def task():
            return fetch_tidal_online_stream_url(tid, tok, cc, quality='LOSSLESS')

        def done(res, err):
            if req_id != self._stream_req_id:
                return
            if err or not res:
                self.explore_status_lbl.setText('Stream indisponível: ' + str(err))
                return
            stream_url, aq = res
            self.player.setSource(QUrl(stream_url))
            self.player.play()
            self.player_track_lbl.setText(f'Online: {title_disp}')
            self.bottom_title.setText(title_only)
            self.bottom_sub.setText(f'{artist_only}')
            q_txt = '16-bit 44.1 kHz FLAC' if aq in ('LOSSLESS', 'HI_RES_LOSSLESS') else f'TIDAL {aq}'
            if hasattr(self, 'bottom_quality_pill'):
                self.bottom_quality_pill.setText(q_txt)
            self.explore_status_lbl.setText(f'▶ Tocando online: {title_disp} ({q_txt})')
            cov_u = str(tr.get('cover_url') or '').replace('/160x160.jpg', '/640x640.jpg')
            if cov_u:
                self._load_thumb_async(
                    cov_u,
                    lambda pix: self._apply_pixmap_visuals(pix, title=title_only, artist=artist_only, meta_line=q_txt),
                )
            else:
                self._apply_pixmap_visuals(QPixmap(), title=title_only, artist=artist_only, meta_line=q_txt)
            # Auto-reload lyrics when on Now Playing tab
            if self.stack.currentIndex() == TAB_NOW_PLAYING:
                mode = self._np_active_mode or 'lyrics'
                if hasattr(self, 'np_drawer'):
                    if self.np_drawer.isHidden():
                        self._open_np_drawer(mode)
                    else:
                        self._load_np_content(mode)
            elif self._np_active_mode and hasattr(self, 'np_drawer') and not self.np_drawer.isHidden():
                self._load_np_content(self._np_active_mode)

        self._run_bg(task, done)

    def explore_play_selected(self):
        self._play_explore_row(self.explore_table.currentRow())

    def explore_play_all(self):
        if self.explore_table.rowCount() > 0:
            self._shuffle_mode = False
            if hasattr(self, 'bottom_shuffle_btn'):
                self.bottom_shuffle_btn.setChecked(False)
            self._play_explore_row(0)

    def explore_play_shuffle(self):
        cnt = self.explore_table.rowCount()
        if cnt > 0:
            import random
            self._shuffle_mode = True
            if hasattr(self, 'bottom_shuffle_btn'):
                self.bottom_shuffle_btn.setChecked(True)
            self._play_explore_row(random.randrange(cnt))

    def explore_similar_selected(self):
        r = self.explore_table.currentRow()
        if r < 0 and self.explore_table.rowCount() > 0:
            r = 0
        it = self.explore_table.item(r, 0) if r >= 0 else None
        if not it:
            QMessageBox.information(self, APP, 'Carregue uma playlist ou selecione uma música para buscar semelhantes.')
            return
        tr = it.data(Qt.UserRole) or {}
        info = read_tidal_token_info()
        tok, cc = info.get('token', ''), info.get('country_code', 'BR')
        if not tok:
            return
        seeds = [tr]
        for row_i in range(0, min(self.explore_table.rowCount(), 40), max(1, min(self.explore_table.rowCount(), 40) // 6)):
            it_row = self.explore_table.item(row_i, 0)
            if it_row:
                d = it_row.data(Qt.UserRole)
                if isinstance(d, dict) and d not in seeds:
                    seeds.append(d)
        exclude_all = self._all_known_exclude_tracks()
        self.explore_status_lbl.setText('Gerando rádio de músicas semelhantes (filtrando já existentes)...')

        def task():
            return fetch_similar_tracks_for_seeds(seeds[:8], tok, country_code=cc, limit=25, extra_exclude_tracks=exclude_all)

        def done(res, err):
            if err or not res:
                self.explore_status_lbl.setText('Sem novas recomendações inéditas no momento.')
                return
            self._populate_explore_table(res, hero_title=f'Semelhantes a {tr.get("artist") or tr.get("title")}', hero_badge='RÁDIO TIDAL • ZERO DUPLICADAS')
            self.explore_status_lbl.setText(f'✨ {len(res)} músicas semelhantes inéditas recomendadas pelo TIDAL!')

        self._run_bg(task, done)

    def explore_download_selected(self):
        urls = []
        tracks_meta = []
        for r in range(self.explore_table.rowCount()):
            it = self.explore_table.item(r, 0)
            if it and it.checkState() == Qt.Checked:
                tr = it.data(Qt.UserRole) or {}
                if tr.get('url'):
                    urls.append(str(tr['url']))
                    tracks_meta.append(dict(tr))
        if not urls:
            QMessageBox.information(self, APP, 'Marque ao menos uma faixa para baixar.')
            return
        htitle = self.explore_hero_title.text().strip() if hasattr(self, 'explore_hero_title') else 'Explorar TIDAL'
        if not htitle or htitle.startswith('Conecte '):
            htitle = 'Explorar TIDAL'
        self._pending_tidal_batch = {'key': urls[0], 'title': htitle, 'urls': urls, 'tracks': tracks_meta}
        self._queued_display_names = {urls[0]: f'{htitle} ({len(urls)} faixas)'}
        self.links.setPlainText(urls[0])
        self._switch(TAB_DOWNLOADS)
        self.add_jobs()

    def export_watch_mp3(self):
        if not self.scan_rows:
            QMessageBox.information(self, APP, 'Nenhuma música listada para converter.')
            return
        ffmpeg_bin = executable('ffmpeg')
        if not ffmpeg_bin:
            QMessageBox.warning(self, APP, 'FFmpeg necessário para converter para MP3.')
            return
        dest = QFileDialog.getExistingDirectory(self, 'Escolher pasta de saída (MP3 256k p/ Huawei Watch Fit 5)', str(self.base))
        if not dest:
            return
        files = [Path(r[6]) for r in self.scan_rows]
        self.lib_summary.setText(f'Convertendo {len(files)} faixa(s) para MP3 256 kbps (Huawei Fit 5)...')

        def task():
            return export_compact_copy(files, Path(dest), codec='mp3', bitrate='256k', ffmpeg_bin=ffmpeg_bin)

        def done(res, err):
            if err:
                QMessageBox.warning(self, APP, str(err))
                return
            self.lib_summary.setText(f'{len(res or [])} música(s) MP3 (Relógio) prontas em: {dest}')
            QMessageBox.information(self, APP, f'⌚ {len(res or [])} arquivo(s) MP3 256k salvos em:\n{dest}')

        self._run_bg(task, done)

    def send_to_phone_or_usb(self):
        folder_str = self.lib_folder_combo.currentData() if hasattr(self, 'lib_folder_combo') else str(self.base)
        src = Path(folder_str or str(self.base))
        if not src.exists():
            QMessageBox.warning(self, APP, 'Pasta de origem não encontrada.')
            return
        src_files = sorted(
            (p for p in src.rglob('*') if p.is_file() and p.suffix.lower() in AUDIO_DOWNLOAD_EXTS and not p.name.startswith('.')),
            key=lambda p: p.name.lower(),
        )
        if not src_files:
            QMessageBox.information(self, APP, 'Nenhum arquivo de áudio encontrado nesta pasta.')
            return

        dlg = DeviceSendDialog(self, src, src_files)
        if dlg.exec() != QDialog.Accepted:
            return
        if dlg.chosen_mode != 'mtp' and dlg.chosen_fs_dir:
            self.settings.setValue('lastDeviceDir', dlg.chosen_fs_dir)
        fmt = dlg.chosen_format
        ffmpeg_bin = executable('ffmpeg')
        if fmt in ('mp3_watch', 'opus') and not ffmpeg_bin:
            QMessageBox.warning(self, APP, 'FFmpeg necessário para converter antes do envio.')
            return

        self.lib_summary.setText(f'Preparando envio de {len(src_files)} faixa(s) para o dispositivo...')

        def task():
            t0 = time.perf_counter()
            tmp_conv: Path | None = None
            send_files = src_files
            try:
                if fmt == 'mp3_watch':
                    tmp_conv = Path(tempfile.mkdtemp(prefix='mlm_send_mp3_'))
                    send_files = export_compact_copy(src_files, tmp_conv, codec='mp3', bitrate='256k', ffmpeg_bin=ffmpeg_bin)
                elif fmt == 'opus':
                    tmp_conv = Path(tempfile.mkdtemp(prefix='mlm_send_opus_'))
                    send_files = export_compact_copy(src_files, tmp_conv, codec='opus', bitrate='160k', ffmpeg_bin=ffmpeg_bin)

                m3u_extra: Path | None = None
                if dlg.create_m3u8 and send_files:
                    m3u_dir = tmp_conv if tmp_conv else Path(tempfile.mkdtemp(prefix='mlm_m3u_'))
                    if tmp_conv is None:
                        tmp_conv = m3u_dir
                    m3u_extra = write_poweramp_m3u8(send_files, src.name, m3u_dir)

                if dlg.chosen_mode == 'mtp':
                    mtp_list = [*send_files, m3u_extra] if (m3u_extra and m3u_extra.is_file()) else send_files
                    copied, skipped = copy_files_to_mtp(mtp_list, dlg.chosen_chain, dlg.chosen_subfolder)
                    dest_label = ' / '.join(dlg.chosen_chain + ([dlg.chosen_subfolder] if dlg.chosen_subfolder else []))
                else:
                    dest_p = Path(dlg.chosen_fs_dir)
                    dest_p.mkdir(parents=True, exist_ok=True)
                    copied, skipped = 0, 0
                    for p in send_files:
                        target = dest_p / p.name
                        if target.is_file() and target.stat().st_size == p.stat().st_size:
                            skipped += 1
                            continue
                        shutil.copy2(p, target)
                        copied += 1
                    if dlg.create_m3u8:
                        write_poweramp_m3u8([dest_p / p.name for p in send_files], src.name, dest_p)
                    dest_label = str(dest_p)
                log_perf('DEVICE_SEND', mode=dlg.chosen_mode, fmt=fmt, copied=copied, skipped=skipped, ms=int((time.perf_counter() - t0) * 1000))
                return copied, skipped, dest_label
            finally:
                if tmp_conv is not None:
                    shutil.rmtree(tmp_conv, ignore_errors=True)

        def done(res, err):
            if err or not res:
                self.lib_summary.setText('Erro no envio: ' + str(err))
                QMessageBox.warning(self, APP, 'Falha ao enviar para o dispositivo:\n' + str(err))
                return
            copied, skipped, dest_label = res
            self.lib_summary.setText(f'Envio concluído: {copied} copiada(s), {skipped} já existente(s) em {dest_label}')
            QMessageBox.information(self, APP, f'Envio concluído!\n\nCopiadas: {copied}\nJá existentes: {skipped}\nDestino: {dest_label}')

        self._run_bg(task, done)

    def _render_blurred_backdrop(self, pix: QPixmap) -> str:
        """Gera a capa desfocada e escurecida usada atrás do player em tela cheia. Retorna o caminho do PNG."""
        try:
            small = pix.toImage().scaled(28, 28, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            big = small.scaled(640, 640, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            canvas = QImage(640, 640, QImage.Format_RGB32)
            canvas.fill(QColor('#080808'))
            p = QPainter(canvas)
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            p.setOpacity(0.55)
            p.drawImage(0, 0, big)
            p.setOpacity(1.0)
            shade = QLinearGradient(0, 0, 0, 640)
            shade.setColorAt(0.0, QColor(8, 8, 8, 120))
            shade.setColorAt(0.6, QColor(8, 8, 8, 190))
            shade.setColorAt(1.0, QColor(8, 8, 8, 250))
            p.fillRect(0, 0, 640, 640, shade)
            p.end()
            out_dir = app_data() / 'np_backdrops'
            out_dir.mkdir(parents=True, exist_ok=True)
            key = hashlib.sha1(bytes(small.constBits())).hexdigest()[:16]
            out = out_dir / f'{key}.png'
            if not out.is_file():
                canvas.save(str(out), 'PNG')
                for old in sorted(out_dir.glob('*.png'), key=lambda q: q.stat().st_mtime)[:-20]:
                    try:
                        old.unlink()
                    except OSError:
                        pass
            return out.as_posix()
        except Exception:
            return ''

    def _apply_pixmap_visuals(self, pix: QPixmap, title: str = '', artist: str = '', meta_line: str = ''):
        r_bg, g_bg, b_bg = 24, 30, 38
        if not pix.isNull():
            img = pix.toImage().scaled(12, 12, Qt.IgnoreAspectRatio, Qt.FastTransformation)
            r_sum = g_sum = b_sum = w_sum = 0
            for y in range(12):
                for x in range(12):
                    col = img.pixelColor(x, y)
                    cr, cg, cb = col.red(), col.green(), col.blue()
                    chroma = max(cr, cg, cb) - min(cr, cg, cb)
                    weight = 6 if chroma > 24 else 1
                    r_sum += cr * weight
                    g_sum += cg * weight
                    b_sum += cb * weight
                    w_sum += weight
            r_bg = max(18, min(130, (r_sum // max(1, w_sum)) * 55 // 100))
            g_bg = max(18, min(130, (g_sum // max(1, w_sum)) * 55 // 100))
            b_bg = max(20, min(130, (b_sum // max(1, w_sum)) * 55 // 100))
            if hasattr(self, 'lib_banner_cover'):
                self.lib_banner_cover.setPixmap(pix.scaled(80, 80, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))
            if hasattr(self, 'art_cover_lbl'):
                self.art_cover_lbl.setPixmap(pix.scaled(152, 152, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            if hasattr(self, 'bottom_art_thumb'):
                self.bottom_art_thumb.setPixmap(pix.scaled(48, 48, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))
            if hasattr(self, 'np_cover_lbl'):
                self.np_cover_lbl.setPixmap(pix.scaled(460, 460, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            if hasattr(self, 'np_radio_thumb'):
                self.np_radio_thumb.setPixmap(pix.scaled(44, 44, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))
            self._np_blur_bg_path = self._render_blurred_backdrop(pix)
        else:
            self._np_blur_bg_path = ''
            for lbl_name, txt in (('lib_banner_cover', '♫'), ('art_cover_lbl', '♦'), ('bottom_art_thumb', '♦'), ('np_cover_lbl', '♦'), ('np_radio_thumb', '♫')):
                lbl = getattr(self, lbl_name, None)
                if lbl is not None:
                    lbl.setPixmap(QPixmap())
                    lbl.setText(txt)

        new_rgb = (r_bg, g_bg, b_bg)
        blur_path = getattr(self, '_np_blur_bg_path', '')
        if blur_path and hasattr(self, 'now_playing_page'):
            # Capa desfocada ao fundo da tela de letras/player (escurecida para manter a leitura)
            self._last_theme_rgb = None
            self.now_playing_page.setStyleSheet(
                f'QFrame#nowplaying {{ border-image: url("{blur_path}") 0 0 0 0 stretch stretch; border-radius:0px; }}'
            )
        elif getattr(self, '_last_theme_rgb', None) != new_rgb:
            self._last_theme_rgb = new_rgb
            if hasattr(self, 'lib_art_banner'):
                self.lib_art_banner.setStyleSheet(
                    f'QFrame#card {{ background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 rgb({r_bg},{g_bg},{b_bg}), stop:1 #0b0b0f); border:1px solid rgba(255,255,255,0.14); border-radius:12px; }}'
                )
            if hasattr(self, 'now_playing_page'):
                self.now_playing_page.setStyleSheet(
                    f'QFrame#nowplaying {{ background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 rgb({min(155, int(r_bg * 1.55))},{min(155, int(g_bg * 1.55))},{min(155, int(b_bg * 1.55))}), stop:0.65 rgb({int(r_bg * 0.72)},{int(g_bg * 0.72)},{int(b_bg * 0.72)}), stop:1 #08080a); border-radius:0px; }}'
                )

        if hasattr(self, 'lib_banner_title') and title:
            self.lib_banner_title.setText(f'{title}' + (f'  •  {artist}' if artist and artist != '—' else ''))
        if hasattr(self, 'lib_banner_sub') and meta_line:
            self.lib_banner_sub.setText(meta_line)
        if hasattr(self, 'np_title_lbl') and title:
            self.np_title_lbl.setText(title)
        if hasattr(self, 'np_artist_lbl'):
            self.np_artist_lbl.setText(artist or 'Artista desconhecido')
        if hasattr(self, 'np_badge_lbl') and meta_line:
            self.np_badge_lbl.setText(meta_line)
        seed_s = f'{artist}-{title}'
        if hasattr(self, 'lib_waveform'):
            self.lib_waveform.set_seed(seed_s)
        if hasattr(self, 'np_waveform'):
            self.np_waveform.set_seed(seed_s)

    def _on_local_cover_ready(self, req_gen: int, path_str: str, img, title: str, artist: str, meta_line: str):
        if self.shutting_down or req_gen != self._local_cover_req:
            return
        pix = QPixmap.fromImage(img) if img is not None else QPixmap()
        if not pix.isNull():
            if len(self._local_cover_cache) >= 32:
                self._local_cover_cache.pop(next(iter(self._local_cover_cache)))
            self._local_cover_cache[path_str] = pix
        self._apply_pixmap_visuals(pix, title=title, artist=artist, meta_line=meta_line)

    def _update_cover_visuals(self, filepath: Path, title: str = '', artist: str = '', meta_line: str = ''):
        p_str = str(filepath)
        cached = self._local_cover_cache.get(p_str)
        if cached is not None:
            self._apply_pixmap_visuals(cached, title=title, artist=artist, meta_line=meta_line)
            return
        if hasattr(self, 'lib_banner_title') and title:
            self.lib_banner_title.setText(f'{title}' + (f'  •  {artist}' if artist and artist != '—' else ''))
        if hasattr(self, 'lib_banner_sub') and meta_line:
            self.lib_banner_sub.setText(meta_line)
        if hasattr(self, 'np_title_lbl') and title:
            self.np_title_lbl.setText(title)
        if hasattr(self, 'np_artist_lbl'):
            self.np_artist_lbl.setText(artist or 'Artista desconhecido')
        if hasattr(self, 'np_badge_lbl') and meta_line:
            self.np_badge_lbl.setText(meta_line)
        self._local_cover_req += 1
        req_gen = self._local_cover_req
        if self.shutting_down or not filepath.is_file():
            self._apply_pixmap_visuals(QPixmap(), title=title, artist=artist, meta_line=meta_line)
            return

        def extract_img():
            try:
                cov_bytes = extract_embedded_cover_bytes(filepath)
                img = QImage.fromData(cov_bytes) if cov_bytes else QImage()
                self._localCoverReady.emit(req_gen, p_str, None if img.isNull() else img, title, artist, meta_line)
            except Exception:
                try:
                    self._localCoverReady.emit(req_gen, p_str, None, title, artist, meta_line)
                except RuntimeError:
                    pass

        self._thumb_pool.submit(extract_img)

    def _apply_pending_library_cover(self):
        args = getattr(self, '_pending_lib_cover_args', None)
        if not args:
            return
        self._pending_lib_cover_args = None
        p, title, artist, meta_line = args
        self._load_track_details(p)
        if not self._current_play_track:
            # Nada tocando: a seleção também serve de prévia no player (comportamento anterior)
            if str(p) == getattr(self, '_last_cover_path', ''):
                return
            self._last_cover_path = str(p)
            self._update_cover_visuals(p, title=title, artist=artist, meta_line=meta_line)

    def _on_library_selection_changed(self):
        r = self.lib_table.currentRow()
        if r < 0 or r >= self.lib_table.rowCount():
            return
        it0 = self.lib_table.item(r, 0)
        if not it0:
            return
        p_str = it0.data(Qt.UserRole) or ''
        if not p_str:
            return
        p = Path(p_str)
        title = it0.text()
        artist = self.lib_table.item(r, 1).text() if self.lib_table.item(r, 1) else ''
        fmt = self.lib_table.item(r, 2).text() if self.lib_table.item(r, 2) else ''
        qual = self.lib_table.item(r, 3).text() if self.lib_table.item(r, 3) else ''
        size = self.lib_table.item(r, 6).text() if self.lib_table.item(r, 6) else ''
        if hasattr(self, 'lib_banner_title'):
            self.lib_banner_title.setText(f'{title}' + (f'  •  {artist}' if artist and artist != '—' else ''))
        if hasattr(self, 'lib_banner_sub'):
            self.lib_banner_sub.setText(f'{fmt} • {qual} • {size}')
        # Seleção atualiza só o painel de detalhes: a capa do player continua sendo a da música tocando.
        self._pending_lib_cover_args = (p, title, artist, f'{fmt} • {qual} • {size}')
        self._pending_lib_cover_timer.start()

    # ───────────────────── Painel de detalhes / metadados da faixa ─────────────────────
    _DETAIL_ROWS = (
        ('album', 'Álbum'), ('album_artist', 'Art. do álbum'), ('featured', 'Participações'),
        ('year', 'Ano'), ('date', 'Lançamento'), ('track', 'Faixa'), ('disc', 'Disco'),
        ('duration', 'Duração'), ('genre', 'Gênero'), ('version', 'Versão'), ('isrc', 'ISRC'),
        ('codec', 'Formato'), ('quality', 'Qualidade'), ('bitrate', 'Bitrate'), ('sample_rate', 'Sample rate'),
        ('bit_depth', 'Bit depth'), ('channels', 'Canais'), ('size', 'Tamanho'), ('lyrics', 'Letra'),
    )

    def _build_track_details_panel(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName('detailsPanel')
        panel.setFixedWidth(300)
        panel.setStyleSheet(
            'QFrame#detailsPanel { background: rgba(18,18,22,0.92); border:1px solid rgba(212,175,55,0.18); border-radius:14px; }'
            'QLabel#dk { color:#8a8a93; font-size:11px; }'
            'QLabel#dv { color:#ececf1; font-size:12px; }'
        )
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setStyleSheet('QScrollArea { background: transparent; } QScrollArea > QWidget > QWidget { background: transparent; }')
        outer.addWidget(scroll)
        body = QWidget()
        scroll.setWidget(body)
        v = QVBoxLayout(body)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(6)
        self.det_cover = QLabel('♫')
        self.det_cover.setFixedSize(232, 232)
        self.det_cover.setAlignment(Qt.AlignCenter)
        self.det_cover.setStyleSheet('background:#141419; border:1px solid #262630; border-radius:10px; color:#D4AF37; font-size:54px;')
        v.addWidget(self.det_cover, alignment=Qt.AlignHCenter)
        v.addSpacing(6)
        self.det_title = QLabel('Nenhuma música selecionada')
        self.det_title.setWordWrap(True)
        self.det_title.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.det_title.setStyleSheet('font-size:16px; font-weight:800; color:#ffffff;')
        self.det_artist = QLabel('')
        self.det_artist.setWordWrap(True)
        self.det_artist.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.det_artist.setStyleSheet('font-size:13px; color:#D4AF37;')
        self.det_badge = QLabel('')
        self.det_badge.setStyleSheet('font-size:11px; color:#0b0b0f; background:#D4AF37; border-radius:6px; padding:2px 8px;')
        self.det_badge.setVisible(False)
        v.addWidget(self.det_title)
        v.addWidget(self.det_artist)
        v.addWidget(self.det_badge, alignment=Qt.AlignLeft)
        v.addSpacing(6)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(5)
        self.det_vals: dict[str, QLabel] = {}
        self.det_keys: dict[str, QLabel] = {}
        for i, (key, label) in enumerate(self._DETAIL_ROWS):
            kl = QLabel(label)
            kl.setObjectName('dk')
            kl.setWordWrap(False)
            kl.setMinimumWidth(96)
            vl = QLabel('—')
            vl.setObjectName('dv')
            vl.setWordWrap(True)
            vl.setMinimumWidth(10)
            vl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            vl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            grid.addWidget(kl, i, 0, alignment=Qt.AlignTop)
            grid.addWidget(vl, i, 1)
            self.det_vals[key] = vl
            self.det_keys[key] = kl
        grid.setColumnStretch(1, 1)
        v.addLayout(grid)
        self.det_status = QLabel('')
        self.det_status.setObjectName('sub')
        self.det_status.setWordWrap(True)
        v.addWidget(self.det_status)
        self.det_fix_btn = ZButton('🏷 Completar metadados desta faixa')
        self.det_fix_btn.setObjectName('chip')
        self.det_fix_btn.setEnabled(False)
        self.det_fix_btn.clicked.connect(self._recover_selected_track_metadata)
        v.addWidget(self.det_fix_btn)
        v.addStretch()
        self._det_path = ''
        return panel

    def _reset_track_details(self, path: Path | None, loading: bool = True):
        """Zera todos os campos: nenhuma informação da faixa anterior pode sobrar."""
        if not hasattr(self, 'det_title'):
            return
        self._det_path = str(path) if path else ''
        self.det_cover.setPixmap(QPixmap())
        self.det_cover.setText('♫')
        self.det_title.setText(path.stem if path else 'Nenhuma música selecionada')
        self.det_artist.setText('Carregando…' if (path and loading) else '')
        self.det_badge.setVisible(False)
        for vl in self.det_vals.values():
            vl.setText('—')
        self.det_status.setText('')
        self.det_fix_btn.setEnabled(False)

    def _load_track_details(self, path: Path):
        if not hasattr(self, 'det_title'):
            return
        self._details_req += 1
        req = self._details_req
        self._reset_track_details(path)
        if self.shutting_down:
            return

        def work():
            meta = read_track_metadata(path)
            img = None
            if meta.get('has_cover') or not meta.get('error'):
                try:
                    cb = extract_embedded_cover_bytes(path)
                    q = QImage.fromData(cb) if cb else QImage()
                    img = None if q.isNull() else q.scaled(232, 232, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
                except Exception:
                    img = None
            try:
                self._trackDetailsReady.emit(req, meta, img)
            except RuntimeError:
                pass

        self._thumb_pool.submit(work)

    def _on_track_details_ready(self, req: int, meta, img):
        if self.shutting_down or req != self._details_req or not isinstance(meta, dict):
            return
        if meta.get('path') != self._det_path:
            return
        p = Path(meta['path'])
        if img is not None:
            self.det_cover.setText('')
            self.det_cover.setPixmap(QPixmap.fromImage(img))
        self.det_title.setText(meta.get('title') or p.stem)
        arts = meta.get('artists') or ([meta['artist']] if meta.get('artist') else [])
        self.det_artist.setText(', '.join(arts) if arts else 'Artista desconhecido')
        if meta.get('lossless') or meta.get('codec'):
            hires = meta.get('lossless') and (int(meta.get('bit_depth') or 0) > 16 or int(meta.get('sample_rate') or 0) > 48000)
            self.det_badge.setText('HI-RES LOSSLESS' if hires else ('LOSSLESS' if meta.get('lossless') else 'COM PERDAS'))
            self.det_badge.setVisible(True)

        def num(a, b):
            return f'{a} de {b}' if a and b else (a or '')

        lyr = '—'
        if meta.get('lyrics'):
            lyr = ('Sincronizada' if meta.get('lyrics_synced') else 'Simples') + (f" ({meta.get('lyrics_source')})" if meta.get('lyrics_source') else '')
        vals = {
            'album': meta.get('album'), 'album_artist': meta.get('album_artist'),
            'featured': ', '.join(meta.get('featured') or []), 'year': meta.get('year'), 'date': meta.get('date'),
            'track': num(meta.get('track_number'), meta.get('track_total')),
            'disc': num(meta.get('disc_number'), meta.get('disc_total')),
            'duration': format_duration(meta.get('duration')), 'genre': meta.get('genre'),
            'version': meta.get('version'), 'isrc': meta.get('isrc'), 'codec': meta.get('codec'),
            'quality': meta.get('quality'),
            'bitrate': f"{round(int(meta.get('bitrate') or 0) / 1000)} kbps" if meta.get('bitrate') else '',
            'sample_rate': f"{int(meta.get('sample_rate') or 0) / 1000:g} kHz" if meta.get('sample_rate') else '',
            'bit_depth': f"{meta.get('bit_depth')} bits" if meta.get('bit_depth') else '',
            'channels': {1: 'Mono', 2: 'Estéreo'}.get(int(meta.get('channels') or 0), str(meta.get('channels') or '')),
            'size': f"{int(meta.get('size') or 0) / (1024 * 1024):.1f} MB" if meta.get('size') else '',
            'lyrics': lyr,
        }
        for k, vl in self.det_vals.items():
            vl.setText(str(vals.get(k) or '—'))
        if meta.get('error'):
            self.det_status.setText(f"⚠ {meta['error']}")
        else:
            miss = missing_fields(meta)
            names = {'title': 'título', 'artist': 'artista', 'album': 'álbum', 'cover': 'capa', 'isrc': 'ISRC', 'date': 'ano'}
            self.det_status.setText(('Faltando: ' + ', '.join(names[m] for m in miss)) if miss else '✓ Metadados completos')
            self.det_fix_btn.setEnabled(bool(miss))
        self.det_status.setToolTip(str(p))

    def _known_track_data_for(self, path: Path) -> dict | None:
        """Dados já guardados pelo app para este arquivo (dicas de faixa das prévias/downloads)."""
        hints = getattr(self, '_track_hints_map', {}) or {}
        if not hints:
            return None
        from track_metadata import _norm, guess_from_filename
        g = guess_from_filename(path)
        stem = _norm(path.stem)
        for h in hints.values():
            if not isinstance(h, dict) or not h.get('title'):
                continue
            t, a = _norm(str(h.get('title') or '')), _norm(str(h.get('artist') or ''))
            if g and _norm(g.get('title', '')) == t and a.startswith(_norm(g.get('artist', ''))[:12]):
                return h
            if t and a and stem in (f'{a} {t}', f'{t}'):
                return h
        return None

    def _recover_selected_track_metadata(self):
        p_str = getattr(self, '_det_path', '')
        if not p_str:
            return
        p = Path(p_str)
        self.det_fix_btn.setEnabled(False)
        self.det_status.setText('Procurando metadados (tags, nome do arquivo, MusicBrainz)…')
        known = self._known_track_data_for(p)

        def done(res, err):
            if err or not res:
                self.det_status.setText(f'Falha: {err}')
            elif res.get('error'):
                self.det_status.setText(f"⚠ {res['error']}")
            else:
                w = res.get('written') or []
                self.det_status.setText((f"✓ Gravado: {', '.join(w)} — fonte: {res.get('source') or '—'}") if w
                                        else 'Nenhuma informação confiável encontrada (nada foi alterado).')
            if str(p) == self._det_path:
                QTimer.singleShot(0, lambda: self._load_track_details(p))

        self._run_bg(lambda: recover_file_metadata(p, known), done)

    def run_metadata_recovery(self):
        """Recuperação em lote: completa metadados de músicas já baixadas, sem baixar nada de novo."""
        folder_str = self.lib_folder_combo.currentData() if hasattr(self, 'lib_folder_combo') else str(self.base)
        target = Path(folder_str or str(self.base))
        if not target.is_dir():
            QMessageBox.information(self, APP, 'A pasta da biblioteca ainda não existe.')
            return
        if getattr(self, '_meta_recovery_running', False):
            self._meta_recovery_cancel = True
            self.lib_summary.setText('Cancelando a recuperação de metadados…')
            return
        ans = QMessageBox.question(
            self, APP,
            f'Completar os metadados das músicas em "{target.name}"?\n\n'
            '• Só campos vazios são preenchidos (nada é sobrescrito nem apagado).\n'
            '• O áudio não é alterado e nada é baixado de novo.\n'
            '• Usa o MusicBrainz (1 consulta por segundo): pode demorar em bibliotecas grandes.\n\n'
            'Clique no botão de novo durante o processo para cancelar.')
        if ans != QMessageBox.Yes:
            return
        self._meta_recovery_running = True
        self._meta_recovery_cancel = False
        if hasattr(self, 'lib_meta_btn'):
            self.lib_meta_btn.setText('⏹ Cancelar recuperação')
        files = [p for p in target.rglob('*') if p.is_file() and p.suffix.lower() in AUDIO_DOWNLOAD_EXTS and not p.name.startswith('.')]
        known_map = {str(p): self._known_track_data_for(p) for p in files}
        progress = {'done': 0, 'fixed': 0, 'failed': 0}

        def tick():
            if getattr(self, '_meta_recovery_running', False):
                self.lib_summary.setText(f"Recuperando metadados… {progress['done']}/{len(files)} • "
                                         f"{progress['fixed']} atualizada(s) • {progress['failed']} com erro")

        timer = QTimer(self)
        timer.setInterval(500)
        timer.timeout.connect(tick)
        timer.start()

        def task():
            report = []
            for p in files:
                if self._meta_recovery_cancel or self.shutting_down:
                    break
                try:
                    cur = read_track_metadata(p)
                    if cur.get('error') or not missing_fields(cur):
                        res = {'path': str(p), 'written': [], 'error': cur.get('error', ''), 'source': ''}
                    else:
                        res = recover_file_metadata(p, known_map.get(str(p)))
                except Exception as exc:
                    res = {'path': str(p), 'written': [], 'error': str(exc), 'source': ''}
                progress['done'] += 1
                if res.get('written'):
                    progress['fixed'] += 1
                if res.get('error'):
                    progress['failed'] += 1
                report.append(res)
            return report

        def done(report, err):
            timer.stop()
            self._meta_recovery_running = False
            if hasattr(self, 'lib_meta_btn'):
                self.lib_meta_btn.setText('🏷 Recuperar Metadados')
            if err:
                self.lib_summary.setText(f'Falha na recuperação de metadados: {err}')
                return
            report = report or []
            fixed = [r for r in report if r.get('written')]
            errs = [r for r in report if r.get('error')]
            log_perf('META_RECOVERY', scanned=len(report), fixed=len(fixed), errors=len(errs),
                     cancelled=int(bool(self._meta_recovery_cancel)))
            self.lib_summary.setText(
                f"Metadados: {len(fixed)} música(s) atualizada(s), {len(errs)} com erro, "
                f"{len(report) - len(fixed) - len(errs)} sem alteração"
                + (' (cancelado)' if self._meta_recovery_cancel else '') + '.')
            if errs:
                det = '\n'.join(f"• {Path(r['path']).name}: {r['error']}" for r in errs[:30])
                QMessageBox.warning(self, APP, f'{len(errs)} arquivo(s) não puderam ser atualizados:\n\n{det}')
            if fixed:
                self.scan_library(force=True)

        self._run_bg(task, done)

    def _play_library_row(self, r: int, open_fullscreen: bool = False):
        if r < 0 or r >= self.lib_table.rowCount():
            return
        self._pending_lib_cover_timer.stop()
        self.lib_table.blockSignals(True)
        self.lib_table.selectRow(r)
        self.lib_table.blockSignals(False)
        it = self.lib_table.item(r, 0)
        path_str = it.data(Qt.UserRole) if it else ''
        if not path_str or not Path(path_str).is_file():
            return
        p = Path(path_str)
        artist = self.lib_table.item(r, 1).text() if self.lib_table.item(r, 1) else ''
        fmt = self.lib_table.item(r, 2).text() if self.lib_table.item(r, 2) else ''
        qual = self.lib_table.item(r, 3).text() if self.lib_table.item(r, 3) else ''
        self._play_source = 'library'
        self._current_play_track = {'title': it.text(), 'artist': artist, 'path': str(p), 'orig_path': str(p)}
        self._lyrics_loaded_track_key = ''
        self._eq_req_id += 1
        req_id = self._eq_req_id
        preset_k = getattr(self, '_eq_preset', 'flat')

        disp = f'{artist} - {it.text()}' if artist and artist != '—' else it.text()
        self.player_track_lbl.setText(f'Tocando: {disp}')
        self.bottom_title.setText(it.text())
        self.bottom_sub.setText(artist if artist and artist != '—' else p.parent.name)
        eq_tag = f' • EQ {EQ_PRESETS[preset_k][0]}' if preset_k != 'flat' else ''
        if hasattr(self, 'bottom_quality_pill'):
            self.bottom_quality_pill.setText(f'{fmt} {qual}{eq_tag}'.strip())
        self._last_cover_path = str(p)
        self._update_cover_visuals(p, title=it.text(), artist=artist, meta_line=f'{fmt} • {qual}{eq_tag}')

        if open_fullscreen:
            self._open_now_playing_mode('lyrics')
        elif self.stack.currentIndex() == TAB_NOW_PLAYING:
            # Auto-reload lyrics/content whenever we're on the Now Playing tab
            mode = self._np_active_mode or 'lyrics'
            if hasattr(self, 'np_drawer'):
                if self.np_drawer.isHidden():
                    self._open_np_drawer(mode)
                else:
                    self._load_np_content(mode)
        elif getattr(self, '_np_active_mode', '') and hasattr(self, 'np_drawer') and not self.np_drawer.isHidden():
            self._load_np_content(self._np_active_mode)

        ffmpeg_bin = executable('ffmpeg')
        if not self._eq_active(preset_k) or not ffmpeg_bin:
            self.player.setSource(QUrl.fromLocalFile(str(p)))
            self.player.play()
            if ffmpeg_bin and not self.shutting_down:
                self._thumb_pool.submit(render_ffmpeg_eq_temp, p, 'bass', app_data() / 'eq_cache', ffmpeg_bin)
        else:
            def task_eq():
                return self._eq_render(p, preset_k, ffmpeg_bin)

            def done_eq(out_p, err):
                if req_id != self._eq_req_id or self.shutting_down:
                    return
                target_play = out_p if (not err and out_p) else p
                self.player.setSource(QUrl.fromLocalFile(str(target_play)))
                self.player.play()

            self._run_bg(task_eq, done_eq)

    def _toggle_play_pause_space(self):
        fw = QApplication.focusWidget()
        from PySide6.QtWidgets import QTextEdit
        if isinstance(fw, (QLineEdit, QPlainTextEdit, QTextEdit)):
            return
        self._toggle_play_pause()

    def _toggle_os_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def _on_escape_pressed(self):
        if self.isFullScreen():
            self.showNormal()
        elif self.stack.currentIndex() == TAB_NOW_PLAYING:
            self._toggle_now_playing_fullscreen()

    def _cycle_eq_preset(self):
        keys = list(EQ_PRESETS.keys())
        cur = getattr(self, '_eq_preset', 'flat')
        nxt = keys[(keys.index(cur) + 1) % len(keys)] if cur in keys else keys[0]
        self._set_eq_preset(nxt)

    def _eq_active(self, key: str) -> bool:
        return bool(self._eq_filter_for(key, 44100))

    def _eq_filter_for(self, key: str, sample_rate: int) -> str:
        key = (key or 'flat').lower()
        if key == 'custom':
            base = eq_filter(self._eq_gains())
        else:
            base = EQ_PRESETS.get(key, ('', ''))[1]
        return combine_filters(base, pitch_filter(self._pitch_semis, sample_rate))

    def _eq_gains(self) -> list[float]:
        return list(self._eq_gain_vals)

    def _eq_render(self, src: Path, key: str, ffmpeg_bin: str | None) -> Path:
        sr = 44100
        try:
            from mutagen import File as _MF
            mf = _MF(src)
            sr = int(getattr(getattr(mf, 'info', None), 'sample_rate', 0) or 44100)
        except Exception:
            pass
        af = self._eq_filter_for(key, sr)
        if not af:
            return src
        return render_ffmpeg_eq_temp(src, key, app_data() / 'eq_cache', ffmpeg_bin, af_override=af)

    def _set_eq_preset(self, key: str, force: bool = False):
        t0 = time.perf_counter()
        k = (key or 'flat').lower()
        if k not in EQ_PRESETS:
            k = 'flat'
        if k == getattr(self, '_eq_preset', 'flat') and not force:
            return
        self._eq_preset = k
        self._eq_req_id += 1
        req_id = self._eq_req_id
        lbl_short = EQ_PRESETS[k][0].split('(')[0].strip()
        if hasattr(self, 'np_eq_btn'):
            self.np_eq_btn.setText(f'🎛 EQ: {lbl_short}')
            self.np_eq_btn.setChecked(k != 'flat')
        if hasattr(self, 'lib_eq_combo'):
            idx = self.lib_eq_combo.findData(k)
            if idx >= 0 and self.lib_eq_combo.currentIndex() != idx:
                self.lib_eq_combo.blockSignals(True)
                self.lib_eq_combo.setCurrentIndex(idx)
                self.lib_eq_combo.blockSignals(False)
        cur = dict(self._current_play_track or {})
        orig_p = Path(cur.get('orig_path') or cur.get('path') or '')
        if not orig_p.is_file():
            if hasattr(self, 'lib_summary'):
                self.lib_summary.setText(f'Preset EQ Poweramp: {EQ_PRESETS[k][0]} (aplicado a faixas locais).')
            return
        resume_pos = max(0, self.player.position())
        was_playing = (self.player.playbackState() == QMediaPlayer.PlayingState)
        ffmpeg_bin = executable('ffmpeg') if self._eq_active(k) else None
        if not self._eq_active(k) or not ffmpeg_bin:
            self.player.setSource(QUrl.fromLocalFile(str(orig_p)))
            self.player.setPosition(resume_pos)
            if was_playing:
                self.player.play()
            log_perf('EQ_APPLY', preset=k, ms=int((time.perf_counter() - t0) * 1000))
            return

        def task():
            return self._eq_render(orig_p, k, ffmpeg_bin)

        def done(out_p, err):
            if req_id != self._eq_req_id or err or not out_p or self.shutting_down:
                return
            self.player.setSource(QUrl.fromLocalFile(str(out_p)))
            self.player.setPosition(resume_pos)
            if was_playing:
                self.player.play()
            log_perf('EQ_APPLY', preset=k, ms=int((time.perf_counter() - t0) * 1000))

        self._run_bg(task, done)

    def _play_selected_track(self):
        self._play_library_row(self.lib_table.currentRow(), open_fullscreen=True)

    def _set_shuffle_mode(self, checked: bool):
        self._shuffle_mode = bool(checked)
        if hasattr(self, 'bottom_shuffle_btn'):
            self.bottom_shuffle_btn.setIcon(_make_player_icon('shuffle', '#D4AF37' if checked else '#929292', 18))

    def _set_repeat_mode(self, checked: bool):
        self._repeat_mode = bool(checked)
        if hasattr(self, 'bottom_repeat_btn'):
            self.bottom_repeat_btn.setIcon(_make_player_icon('repeat', '#D4AF37' if checked else '#929292', 18))

    def _play_next_track(self):
        import random
        self._maybe_extend_radio()
        if self._play_source == 'explore' and hasattr(self, 'explore_table') and self.explore_table.rowCount() > 0:
            cnt = self.explore_table.rowCount()
            cur = self.explore_table.currentRow()
            nxt = random.randrange(cnt) if self._shuffle_mode else (cur + 1) % cnt
            self._play_explore_row(nxt)
            return
        if not hasattr(self, 'lib_table') or self.lib_table.rowCount() == 0:
            return
        cnt = self.lib_table.rowCount()
        cur = self.lib_table.currentRow()
        nxt = random.randrange(cnt) if self._shuffle_mode else (cur + 1) % cnt
        self._play_library_row(nxt)

    def _play_prev_track(self):
        if self._play_source == 'explore' and hasattr(self, 'explore_table') and self.explore_table.rowCount() > 0:
            cnt = self.explore_table.rowCount()
            cur = self.explore_table.currentRow()
            prv = (cur - 1) % cnt
            self._play_explore_row(prv)
            return
        if not hasattr(self, 'lib_table') or self.lib_table.rowCount() == 0:
            return
        cnt = self.lib_table.rowCount()
        cur = self.lib_table.currentRow()
        prv = (cur - 1) % cnt
        self._play_library_row(prv)

    # ------------------------------------------------------------------ decks / automix
    def _make_deck(self):
        out = QAudioOutput(self)
        out.setVolume(0.0)
        pl = QMediaPlayer(self)
        pl.setAudioOutput(out)
        try:
            pl.setPlaybackRate(float(getattr(self, '_playback_rate', 1.0)))
        except Exception:
            pass
        return pl, out

    def _attach_deck(self, pl):
        pl.positionChanged.connect(self._on_player_pos)
        pl.sourceChanged.connect(self._on_player_source_changed)
        pl.durationChanged.connect(self._on_player_dur)
        pl.playbackStateChanged.connect(self._on_player_state)
        pl.mediaStatusChanged.connect(self._on_player_media_status)
        pl.errorOccurred.connect(self._on_player_error)

    def _detach_deck(self, pl):
        for sig in (pl.positionChanged, pl.sourceChanged, pl.durationChanged, pl.playbackStateChanged,
                    pl.mediaStatusChanged, pl.errorOccurred):
            try:
                sig.disconnect()
            except (RuntimeError, TypeError):
                pass

    def _seek(self, pos_ms: int):
        self._finish_crossfade()
        self.player.setPosition(int(pos_ms))

    def _on_volume_slider(self, v: int):
        self._user_volume = max(0.0, min(1.0, v / 100.0))
        self.settings.setValue('volume', int(v))
        self._apply_deck_volume()

    def _apply_deck_volume(self):
        if not hasattr(self, 'audio_output'):
            return
        vol = self._user_volume * self._norm_gain * self._fade_in_factor * self.sleep_timer.volume_factor()
        self.audio_output.setVolume(max(0.0, min(1.0, vol)))

    def _crossfade_ms(self) -> int:
        try:
            return int(float(self.settings.value('crossfadeSec', 6)) * 1000)
        except (TypeError, ValueError):
            return 6000

    def _maybe_start_crossfade(self, pos_ms: int):
        if self._xfade is not None or not self._repeat_mode or self.shutting_down:
            return
        if self.sleep_timer.end_of_track or self._play_source not in ('library', 'explore'):
            return
        if self.player.playbackState() != QMediaPlayer.PlayingState:
            return
        dur = self.player.duration()
        start = crossfade_start_ms(dur, self._crossfade_ms())
        if start < 0 or pos_ms < start or pos_ms >= dur - 200:
            return
        fade_ms = effective_fade_ms(dur, self._crossfade_ms())
        old_pl, old_out = self.player, self.audio_output
        self._detach_deck(old_pl)
        self.player, self.audio_output = self._make_deck()
        self._attach_deck(self.player)
        self._xfade = {'pl': old_pl, 'out': old_out, 'base': old_out.volume(), 't0': time.monotonic(), 'ms': fade_ms}
        self._fade_in_factor = 0.0
        self._norm_gain = 1.0
        log_perf('AUTOMIX_START', fade_ms=fade_ms, at_ms=pos_ms, dur_ms=dur)
        self._xfade_timer.start()
        self._play_next_track()
        self._apply_deck_volume()

    def _xfade_tick(self):
        xf = self._xfade
        if xf is None:
            self._xfade_timer.stop()
            return
        t = (time.monotonic() - xf['t0']) * 1000 / max(1, xf['ms'])
        g_out, g_in = crossfade_gains(t)
        try:
            xf['out'].setVolume(max(0.0, xf['base'] * g_out))
        except RuntimeError:
            pass
        # O deck novo só "entra" quando já está tocando de fato (stream/EQ podem demorar a carregar)
        if self.player.playbackState() == QMediaPlayer.PlayingState:
            self._fade_in_factor = g_in
        else:
            xf['t0'] = min(xf['t0'] + 0.03, time.monotonic())
        self._apply_deck_volume()
        if t >= 1.0:
            self._finish_crossfade()

    def _finish_crossfade(self):
        xf, self._xfade = self._xfade, None
        self._xfade_timer.stop()
        self._fade_in_factor = 1.0
        if xf is not None:
            try:
                xf['pl'].stop()
                xf['pl'].deleteLater()
                xf['out'].deleteLater()
            except RuntimeError:
                pass
        self._apply_deck_volume()

    # ------------------------------------------------------------------ normalização / prefetch / timer / falhas
    def _on_player_source_changed(self, _url=None):
        self._sync_favorite_btn()
        self.stall_guard.reset()
        self._record_play_history()
        cur = self._current_play_track or {}
        p_str = str(cur.get('orig_path') or cur.get('path') or '')
        self._norm_gain = 1.0
        if p_str and Path(p_str).is_file() and str(self.settings.value('normalize', 'true')) == 'true':
            cached = self.loudness_cache.get(Path(p_str))
            if cached:
                self._norm_gain = normalization_gain(cached.get('input_i'), cached.get('input_tp'))
            else:
                self._measure_loudness_async(Path(p_str), apply_if_current=True)
        self._apply_deck_volume()
        QTimer.singleShot(1500, self._prefetch_next)

    def _measure_loudness_async(self, src: Path, apply_if_current: bool = False):
        ffmpeg_bin = executable('ffmpeg')
        if not ffmpeg_bin or not src.is_file():
            return

        def task():
            try:
                res = subprocess.run(loudnorm_cmd(ffmpeg_bin, src), capture_output=True, text=True,
                                     encoding='utf-8', errors='replace', creationflags=NO_WINDOW, timeout=120)
            except Exception:
                return None
            m = parse_loudnorm(res.stderr)
            if m:
                self.loudness_cache.put(src, m)
            return m

        def done(m, err):
            if not m or err or not apply_if_current:
                return
            cur = self._current_play_track or {}
            if str(cur.get('orig_path') or cur.get('path') or '') == str(src):
                self._norm_gain = normalization_gain(m.get('input_i'), m.get('input_tp'))
                self._apply_deck_volume()

        self._run_bg(task, done)

    def _prefetch_next(self):
        """N+1: mede o volume e busca a letra da próxima faixa antes dela começar."""
        if self._play_source != 'library' or not hasattr(self, 'lib_table') or self._shuffle_mode:
            return
        nxt = next_index(self.lib_table.currentRow(), self.lib_table.rowCount())
        it = self.lib_table.item(nxt, 0) if nxt >= 0 else None
        p_str = it.data(Qt.UserRole) if it else ''
        if not p_str or not Path(p_str).is_file():
            return
        p = Path(p_str)
        if str(self.settings.value('normalize', 'true')) == 'true' and not self.loudness_cache.get(p):
            self._measure_loudness_async(p)

    def _on_audio_tick(self):
        st = self.sleep_timer
        if st.deadline:
            self._apply_deck_volume()
            if st.expired():
                st.cancel()
                self._finish_crossfade()
                self.player.pause()
                self._apply_deck_volume()
                self._log('☾ Timer: reprodução pausada.')
            self._update_sleep_btn()
        act = self.stall_guard.action()
        if act == 'reopen' and self._play_source == 'explore' and hasattr(self, 'explore_table'):
            self._pending_seek_ms = max(0, self.player.position())
            self._log('⟳ Stream travado: reconectando na mesma posição...')
            self._play_explore_row(self.explore_table.currentRow())
        elif act == 'skip':
            self._log('⏭ Stream não voltou: pulando para a próxima faixa.')
            self._play_next_track()

    def _on_player_error(self, error=None, error_string: str = ''):
        msg = error_string or (self.player.errorString() if hasattr(self.player, 'errorString') else '')
        log_perf('PLAYER_ERROR', source=self._play_source, err=f'"{msg[:80]}"')
        if self._play_source == 'explore' and self.stall_guard.retries < self.stall_guard.max_retries:
            self.stall_guard.retries += 1
            self._pending_seek_ms = max(0, self.player.position())
            QTimer.singleShot(800, lambda: self._play_explore_row(self.explore_table.currentRow()))
        elif self._repeat_mode:
            self._log(f'⚠ Não foi possível tocar esta faixa ({msg or "erro"}). Indo para a próxima.')
            QTimer.singleShot(1000, self._play_next_track)

    def _set_sleep_timer(self, minutes: int):
        if minutes < 0:
            self.sleep_timer.set_end_of_track()
        elif minutes == 0:
            self.sleep_timer.cancel()
        else:
            self.sleep_timer.set_minutes(minutes)
        self._apply_deck_volume()
        self._update_sleep_btn()

    def _update_sleep_btn(self):
        btn = getattr(self, 'bottom_sleep_btn', None)
        if btn is None:
            return
        lbl = self.sleep_timer.label()
        btn.setChecked(self.sleep_timer.active)
        btn.setText('☾ ' + lbl if lbl else '☾')
        btn.setToolTip(f'Timer para dormir: {lbl}' if lbl else 'Timer para dormir')

    def open_audio_settings(self):
        """Painel de áudio: EQ de 5 bandas, tom, velocidade, crossfade (Automix) e normalização."""
        dlg = QDialog(self)
        dlg.setWindowTitle('Áudio')
        dlg.setMinimumWidth(560)
        lay = QVBoxLayout(dlg)
        lay.setSpacing(12)
        head = QLabel('Ajustes de áudio')
        head.setObjectName('headline')
        lay.addWidget(head)
        info = QLabel('Equalizador e tom valem para músicas da biblioteca local (o arquivo original nunca é alterado). '
                      'Velocidade, crossfade e normalização valem para tudo que tocar.')
        info.setObjectName('sub')
        info.setWordWrap(True)
        lay.addWidget(info)

        eq_card = QFrame()
        eq_card.setObjectName('card')
        eq_l = QVBoxLayout(eq_card)
        eq_l.addWidget(QLabel('<b>Equalizador de 5 bandas</b>'))
        bands = QHBoxLayout()
        sliders: list[QSlider] = []
        gains = self._eq_gains()
        for hz, g in zip((60, 230, 910, 3600, 14000), gains):
            col = QVBoxLayout()
            val = QLabel(f'{g:+.0f} dB')
            val.setAlignment(Qt.AlignCenter)
            val.setObjectName('goldlabel')
            sl = QSlider(Qt.Vertical)
            sl.setRange(-12, 12)
            sl.setValue(int(round(g)))
            sl.setMinimumHeight(140)
            sl.valueChanged.connect(lambda v, lab=val: lab.setText(f'{v:+d} dB'))
            cap = QLabel(f'{hz // 1000}k' if hz >= 1000 else f'{hz}')
            cap.setAlignment(Qt.AlignCenter)
            cap.setObjectName('sub')
            col.addWidget(val)
            col.addWidget(sl, alignment=Qt.AlignHCenter)
            col.addWidget(cap)
            bands.addLayout(col)
            sliders.append(sl)
        eq_l.addLayout(bands)
        presets_row = QHBoxLayout()
        for name, vals in (('Plano', [0, 0, 0, 0, 0]), ('Graves', [6, 3, 0, 0, 1]), ('Vocal', [-2, 0, 3, 3, 1]),
                           ('Rock', [4, 1, -1, 3, 4]), ('Eletrônica', [5, 1, -2, 2, 4])):
            b = ZButton(name)
            b.setObjectName('chip')
            b.clicked.connect(lambda _=False, v=vals: [sl.setValue(x) for sl, x in zip(sliders, v)])
            presets_row.addWidget(b)
        presets_row.addStretch()
        eq_l.addLayout(presets_row)
        lay.addWidget(eq_card)

        tune = QFrame()
        tune.setObjectName('card')
        form = QFormLayout(tune)
        pitch = QSlider(Qt.Horizontal)
        pitch.setRange(-6, 6)
        pitch.setValue(int(round(self._pitch_semis)))
        pitch_lbl = QLabel(f'{pitch.value():+d} semitons')
        pitch.valueChanged.connect(lambda v: pitch_lbl.setText(f'{v:+d} semitons'))
        prow = QHBoxLayout()
        prow.addWidget(pitch, 1)
        prow.addWidget(pitch_lbl)
        form.addRow('Tom', prow)
        speed = ZComboBox()
        for r in SPEED_STEPS:
            speed.addItem(f'{r:g}×', r)
        speed.setCurrentIndex(max(0, speed.findData(self._playback_rate)))
        form.addRow('Velocidade', speed)
        xf = QSlider(Qt.Horizontal)
        xf.setRange(0, 12)
        xf.setValue(int(round(self._crossfade_ms() / 1000)))
        xf_lbl = QLabel('')
        upd_xf = lambda v: xf_lbl.setText('Desligado' if v == 0 else f'{v} s')
        upd_xf(xf.value())
        xf.valueChanged.connect(upd_xf)
        xrow = QHBoxLayout()
        xrow.addWidget(xf, 1)
        xrow.addWidget(xf_lbl)
        form.addRow('Crossfade (Automix)', xrow)
        norm = ZCheckBox('Normalizar volume entre músicas (EBU R128, alvo −14 LUFS)')
        norm.setChecked(str(self.settings.value('normalize', 'true')) == 'true')
        form.addRow('', norm)
        lay.addWidget(tune)

        row = QHBoxLayout()
        row.addStretch()
        b_cancel = ZButton('Cancelar')
        b_cancel.clicked.connect(dlg.reject)
        b_ok = ZButton('Aplicar')
        b_ok.setObjectName('primary')
        b_ok.clicked.connect(dlg.accept)
        row.addWidget(b_cancel)
        row.addWidget(b_ok)
        lay.addLayout(row)
        if dlg.exec() != QDialog.Accepted:
            return
        new_gains = clamp_gains([sl.value() for sl in sliders])
        eq_changed = new_gains != self._eq_gains() or float(pitch.value()) != self._pitch_semis
        self._eq_gain_vals = new_gains
        self._pitch_semis = float(pitch.value())
        self.settings.setValue('eqGains', json.dumps(new_gains))
        self.settings.setValue('pitchSemitones', self._pitch_semis)
        self.settings.setValue('crossfadeSec', xf.value())
        self.settings.setValue('normalize', 'true' if norm.isChecked() else 'false')
        self._set_playback_rate(float(speed.currentData() or 1.0))
        if not norm.isChecked():
            self._norm_gain = 1.0
            self._apply_deck_volume()
        else:
            self._on_player_source_changed()
        if eq_changed:
            target = 'custom' if any(abs(g) >= 0.1 for g in new_gains) else (
                self._eq_preset if self._eq_preset != 'custom' else 'flat')
            self._set_eq_preset(target, force=True)
        log_perf('AUDIO_SETTINGS', eq=','.join(f'{g:g}' for g in new_gains), pitch=self._pitch_semis,
                 rate=self._playback_rate, xfade=xf.value(), norm=int(norm.isChecked()))

    def _set_playback_rate(self, rate: float):
        self._playback_rate = float(rate)
        self.settings.setValue('playbackRate', self._playback_rate)
        try:
            self.player.setPlaybackRate(self._playback_rate)
        except Exception:
            pass

    def _toggle_play_pause(self):
        if self.player.playbackState() == QMediaPlayer.PlayingState:
            self._finish_crossfade()
            self.player.pause()
        elif self.player.source().isValid():
            self.player.play()
        elif self._play_source == 'explore' and hasattr(self, 'explore_table') and self.explore_table.rowCount() > 0:
            self._play_explore_row(max(0, self.explore_table.currentRow()))
        else:
            self._play_library_row(max(0, self.lib_table.currentRow()))

    def _on_player_pos(self, pos_ms: int):
        self._maybe_start_crossfade(pos_ms)
        if not self.player_slider.isSliderDown():
            self.player_slider.setValue(pos_ms)
        if hasattr(self, 'bottom_seek_slider') and not self.bottom_seek_slider.isSliderDown():
            self.bottom_seek_slider.setValue(pos_ms)
        dur = max(0, self.player.duration())
        cur_sec = pos_ms // 1000
        if cur_sec != getattr(self, '_last_ui_sec', -1) or dur != getattr(self, '_last_ui_dur', -1):
            self._last_ui_sec = cur_sec
            self._last_ui_dur = dur
            cur_s = f'{pos_ms // 60000:02d}:{(pos_ms // 1000) % 60:02d}'
            tot_s = f'{dur // 60000:02d}:{(dur // 1000) % 60:02d}'
            self.player_time_lbl.setText(f'{cur_s} / {tot_s}')
            if hasattr(self, 'bottom_time_cur'):
                self.bottom_time_cur.setText(f'{pos_ms // 60000}:{(pos_ms // 1000) % 60:02d}')
            if hasattr(self, 'bottom_time_tot'):
                self.bottom_time_tot.setText(f'{dur // 60000}:{(dur // 1000) % 60:02d}')
        if hasattr(self, 'lib_waveform'):
            self.lib_waveform.set_progress(pos_ms, dur)
        if hasattr(self, 'np_waveform'):
            self.np_waveform.set_progress(pos_ms, dur)
        if hasattr(self, 'np_lyrics_view') and self.np_lyrics_view.isVisible():
            self.np_lyrics_view.update_position(pos_ms)

    def _on_player_dur(self, dur_ms: int):
        d = max(0, dur_ms)
        self.player_slider.setRange(0, d)
        if hasattr(self, 'bottom_seek_slider'):
            self.bottom_seek_slider.setRange(0, d)

    def _on_player_state(self, state):
        is_playing = (state == QMediaPlayer.PlayingState)
        self.play_btn.setText('⏸' if is_playing else '▶')
        if hasattr(self, 'bottom_play_btn'):
            self.bottom_play_btn.setIcon(_make_player_icon('pause' if is_playing else 'play', '#ffffff', 22))
        if hasattr(self, 'np_play_btn'):
            self.np_play_btn.setIcon(_make_player_icon('pause' if is_playing else 'play', '#ffffff', 22))
        if hasattr(self, 'lib_waveform'):
            self.lib_waveform.set_playing(is_playing)
        if hasattr(self, 'np_waveform'):
            self.np_waveform.set_playing(is_playing)
        if hasattr(self, 'np_lyrics_view'):
            self.np_lyrics_view.set_playing(is_playing, self.player.position())
        self._refresh_live_dots()

    def _on_player_media_status(self, status):
        if status == QMediaPlayer.StalledMedia:
            self.stall_guard.on_stalled()
        elif status in (QMediaPlayer.BufferedMedia, QMediaPlayer.LoadedMedia):
            self.stall_guard.on_playing()
            if self._pending_seek_ms >= 0 and status == QMediaPlayer.BufferedMedia:
                self.player.setPosition(self._pending_seek_ms)
                self._pending_seek_ms = -1
        if status == QMediaPlayer.EndOfMedia and self.sleep_timer.end_of_track:
            self.sleep_timer.cancel()
            self._update_sleep_btn()
            self._log('☾ Timer: reprodução pausada no fim da faixa.')
            return
        if status == QMediaPlayer.EndOfMedia and self._repeat_mode and not self.shutting_down:
            QTimer.singleShot(120, self._play_next_track)

    def _sync_np_tab_checks(self):
        active = self._np_active_mode if (hasattr(self, 'np_drawer') and not self.np_drawer.isHidden()) else ''
        if hasattr(self, 'np_tab_lyrics'):
            self.np_tab_lyrics.setChecked(active == 'lyrics')
        if hasattr(self, 'np_tab_credits'):
            self.np_tab_credits.setChecked(active == 'credits')
        if hasattr(self, 'np_tab_similar'):
            self.np_tab_similar.setChecked(active == 'similar')

    def _open_np_drawer(self, mode: str):
        if not hasattr(self, 'np_drawer'):
            return
        if not self.np_drawer.isHidden() and self._np_active_mode == mode:
            self.np_drawer.setVisible(False)
            self._np_active_mode = ''
            self._sync_np_tab_checks()
            return
        was_hidden = self.np_drawer.isHidden()
        self._np_active_mode = mode
        self.np_drawer.setVisible(True)
        self._sync_np_tab_checks()
        self._load_np_content(mode)
        if was_hidden:
            self._animate_widget_reveal(self.np_drawer, duration=165)

    def _queue_single_track_quick(self, tr: dict, btn: QPushButton | None = None):
        u = str(tr.get('url') or '').strip()
        if not u:
            return
        tid_k = _tidal_track_id(tr)
        if tid_k:
            self._track_hints_map[tid_k] = tr
        disp = f"{tr.get('artist', '')} - {tr.get('title', '')}".strip(' -') or u
        self._queued_display_names = {u: disp}
        existing = self.links.toPlainText().strip()
        self.links.setPlainText(f'{existing}\n{u}'.strip() if existing else u)
        self.add_jobs()
        if btn is not None:
            btn.setText('✓')
            btn.setEnabled(False)

    def _populate_np_similar_items(self, items: list[dict]):
        self.np_similar_list.clear()
        for t in items:
            it = QListWidgetItem()
            it.setSizeHint(QSize(0, 56))
            it.setData(Qt.UserRole, t)
            self.np_similar_list.addItem(it)

            row_w = QWidget()
            row_w.setStyleSheet('background: transparent;')
            rl = QHBoxLayout(row_w)
            rl.setContentsMargins(6, 4, 8, 4)
            rl.setSpacing(10)

            cov_lbl = QLabel('♫')
            cov_lbl.setFixedSize(40, 40)
            cov_lbl.setAlignment(Qt.AlignCenter)
            cov_lbl.setStyleSheet('background: rgba(255,255,255,0.08); border-radius: 6px; color: #D4AF37;')
            rl.addWidget(cov_lbl)

            tx_l = QVBoxLayout()
            tx_l.setSpacing(1)
            t_lbl = QLabel(str(t.get('title') or ''))
            t_lbl.setStyleSheet('font-weight: 700; font-size: 13px; color: #ffffff; background: transparent;')
            a_lbl = QLabel(str(t.get('artist') or ''))
            a_lbl.setStyleSheet('font-size: 11px; color: rgba(255,255,255,0.68); background: transparent;')
            tx_l.addWidget(t_lbl)
            tx_l.addWidget(a_lbl)
            rl.addLayout(tx_l, stretch=1)

            add_btn = ZButton('+')
            add_btn.setFixedSize(30, 30)
            add_btn.setStyleSheet(
                'QPushButton { background: rgba(255,255,255,0.14); border: 1px solid rgba(255,255,255,0.28); '
                'border-radius: 15px; color: #ffffff; font-weight: 800; font-size: 16px; padding: 0px; }'
                'QPushButton:hover { background: #D4AF37; color: #000000; border-color: #D4AF37; }'
            )
            add_btn.setToolTip('Baixar esta música em FLAC agora')
            add_btn.clicked.connect(lambda _=False, tr_ref=dict(t), b_ref=add_btn: self._queue_single_track_quick(tr_ref, b_ref))
            rl.addWidget(add_btn)

            self.np_similar_list.setItemWidget(it, row_w)
            if t.get('cover_url'):
                self._load_thumb_async(
                    str(t['cover_url']),
                    lambda pix, cl=cov_lbl: cl.setPixmap(pix.scaled(40, 40, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)),
                )

    # --- Biblioteca: visões (Músicas / Artistas / Álbuns / Favoritos), busca e favoritos -------------
    def _open_library_view(self, view: str):
        self._lib_view = view if view in ('songs', 'artists', 'albums', 'favorites') else 'songs'
        if view in ('songs', 'favorites', 'artists', 'albums'):
            self._lib_group_filter = ('', '')
        if self.stack.currentIndex() != TAB_LIBRARY:
            self._switch(TAB_LIBRARY)
        else:
            self._switch(TAB_LIBRARY, record=False)
        self._apply_library_filters()

    def _set_library_group_filter(self, kind: str, value: str):
        self._lib_group_filter = (kind, value)
        if not kind:
            self._lib_view = 'songs'
        self._switch(TAB_LIBRARY, record=False)
        self._apply_library_filters()

    def _row_album(self, path_str: str) -> str:
        e = self.library_index.entries.get(path_str)
        return (e.album if e and e.album else '') or 'Sem álbum'

    def _apply_library_filters(self):
        if not hasattr(self, 'lib_table'):
            return
        view = self._lib_view
        for k, b in getattr(self, 'lib_view_btns', {}).items():
            b.setChecked(k == view and not self._lib_group_filter[0])
        kind, value = self._lib_group_filter
        if kind:
            self.lib_filter_chip.setText(f'✕  {"Artista" if kind == "artist" else "Álbum"}: {value}')
        self.lib_filter_chip.setVisible(bool(kind))
        show_groups = view in ('artists', 'albums') and not kind
        self.lib_group_list.setVisible(show_groups)
        self.lib_table.setVisible(not show_groups)
        query = ' '.join(self.lib_search.text().casefold().split()) if hasattr(self, 'lib_search') else ''
        if show_groups:
            groups: dict[str, int] = {}
            for r in range(self.lib_table.rowCount()):
                it = self.lib_table.item(r, 0)
                p_str = it.data(Qt.UserRole) if it else ''
                art_it = self.lib_table.item(r, 1)
                key = (art_it.text() if art_it else '') if view == 'artists' else self._row_album(p_str)
                key = key if key and key != '—' else ('Artista desconhecido' if view == 'artists' else 'Sem álbum')
                if query and query not in key.casefold():
                    continue
                groups[key] = groups.get(key, 0) + 1
            self.lib_group_list.clear()
            for name in sorted(groups, key=lambda n: (-groups[n], n.casefold())):
                gi = QListWidgetItem(f'{name}   ·   {groups[name]} música(s)')
                gi.setData(Qt.UserRole, name)
                self.lib_group_list.addItem(gi)
            if not groups:
                self.lib_group_list.addItem('Nada encontrado. Clique em ↻ Atualizar para ler a pasta.')
            return
        favs = self._favorites
        shown = 0
        self.lib_table.setUpdatesEnabled(False)
        try:
            for r in range(self.lib_table.rowCount()):
                it = self.lib_table.item(r, 0)
                p_str = it.data(Qt.UserRole) if it else ''
                visible = True
                if view == 'favorites' and not kind:
                    visible = p_str in favs
                if visible and kind == 'artist':
                    a_it = self.lib_table.item(r, 1)
                    visible = (a_it.text() if a_it else '') == value or (value == 'Artista desconhecido' and (not a_it or a_it.text() in ('', '—')))
                if visible and kind == 'album':
                    visible = self._row_album(p_str) == value
                if visible and query:
                    hay = ' '.join((self.lib_table.item(r, c).text() if self.lib_table.item(r, c) else '') for c in (0, 1, 2, 3)).casefold()
                    visible = all(tok in hay for tok in query.split())
                self.lib_table.setRowHidden(r, not visible)
                shown += int(visible)
        finally:
            self.lib_table.setUpdatesEnabled(True)
        if view == 'favorites' and not kind and shown == 0 and self.lib_table.rowCount():
            self.lib_summary.setText('Nenhum favorito nesta pasta ainda. Toque uma música e use o ♡ no player.')
        elif query or kind or view == 'favorites':
            self.lib_summary.setText(f'{shown} de {self.lib_table.rowCount()} música(s) exibida(s)')

    def _on_library_group_clicked(self, item: QListWidgetItem):
        name = item.data(Qt.UserRole)
        if not name:
            return
        self._set_library_group_filter('artist' if self._lib_view == 'artists' else 'album', str(name))

    def _save_favorites(self):
        self.settings.setValue('favorites', json.dumps(sorted(self._favorites), ensure_ascii=False))

    def _toggle_current_favorite(self):
        cur = self._current_play_track or {}
        p_str = str(cur.get('orig_path') or cur.get('path') or '')
        if not p_str or not Path(p_str).is_file():
            self.bottom_fav_btn.setChecked(False)
            self._log('♡ Favoritos funcionam com músicas da sua biblioteca local.')
            return
        if p_str in self._favorites:
            self._favorites.discard(p_str)
        else:
            self._favorites.add(p_str)
        self._save_favorites()
        self._sync_favorite_btn()
        if self._lib_view == 'favorites':
            self._apply_library_filters()

    def _sync_favorite_btn(self):
        if not hasattr(self, 'bottom_fav_btn'):
            return
        cur = self._current_play_track or {}
        p_str = str(cur.get('orig_path') or cur.get('path') or '')
        fav = bool(p_str) and p_str in self._favorites
        self.bottom_fav_btn.setChecked(fav)
        self.bottom_fav_btn.setIcon(_make_player_icon('heart_filled' if fav else 'heart',
                                                      C_GOLD if fav else '#cfcfcf', 18))

    # ------------------------------------------------------------------ Início (estilo Apple Music)
    # ------------------------------------------------------------------ barra lateral recolhível
    def _set_sidebar_compact(self, compact: bool):
        self._side_compact = bool(compact)
        self.settings.setValue('sidebarCompact', 'true' if compact else 'false')
        self._sidebar_frame.setFixedWidth(72 if compact else 236)
        self._side_brand_title.setVisible(not compact)
        self._side_brand_mark.setVisible(not compact)
        for w in (getattr(self, '_side_pl_ref', None), getattr(self, '_side_tip', None)):
            if w is not None:
                w.setVisible(not compact)
        m = 6 if compact else 10
        self._side_layout.setContentsMargins(m, 12, m, 12)
        for lbl in getattr(self, '_side_section_labels', []):
            lbl.setVisible(not compact)
        for w in (getattr(self, 'sidebar_playlists_list', None), getattr(self, 'right_open_last_btn', None),
                  getattr(self, 'sidebar_queue_lbl', None)):
            if w is not None:
                w.setVisible(not compact)
        for b in self.nav_buttons:
            b.compact = compact
            b.update()
        self.side_collapse_btn.setIcon(QIcon(_make_line_icon('expand' if compact else 'collapse', '#929292', 18)))

    # ------------------------------------------------------------------ Rádio (estações estilo Apple Music / YumaPlayer)
    def _make_radio(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 4, 4, 18)
        lay.setSpacing(6)
        top = QHBoxLayout()
        head = QVBoxLayout()
        t = QLabel('Rádio')
        t.setObjectName('headline')
        self.radio_sub = QLabel('Estações que não acabam: começam numa música ou artista e seguem com faixas parecidas.')
        self.radio_sub.setObjectName('sub')
        self.radio_sub.setWordWrap(True)
        head.addWidget(t)
        head.addWidget(self.radio_sub)
        top.addLayout(head, 1)
        lay.addLayout(top)
        self.radio_sections: dict[str, tuple[QLabel, QListWidget]] = {}
        for key, title in (('artists', 'Estações dos seus artistas'), ('tracks', 'A partir do que você ouviu'),
                           ('genres', 'Estações por estilo')):
            hdr = QLabel(f'{title}  ›')
            hdr.setObjectName('hometitle')
            lst = QListWidget()
            lst.setObjectName('homerow')
            lst.setViewMode(QListWidget.IconMode)
            lst.setFlow(QListWidget.LeftToRight)
            lst.setWrapping(False)
            lst.setMovement(QListWidget.Static)
            lst.setIconSize(QSize(196, 196))
            lst.setGridSize(QSize(216, 254))
            lst.setFixedHeight(272)
            lst.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
            lst.setWordWrap(True)
            lst.itemClicked.connect(self._on_radio_card_clicked)
            lay.addWidget(hdr)
            lay.addWidget(lst)
            self.radio_sections[key] = (hdr, lst)
        lay.addStretch()
        self.stack.addWidget(page)

    def _radio_card(self, lst: QListWidget, title: str, subtitle: str, payload: dict, kicker: str = 'Rádio',
                    palette: str = '', photo_url: str = '', local_path: str = ''):
        it = QListWidgetItem(f'{title}\n{subtitle}' if subtitle else title)
        it.setData(Qt.UserRole, payload)
        it.setToolTip(f'{kicker}: {title}')
        it.setTextAlignment(Qt.AlignLeft | Qt.AlignTop)
        size = 196

        def paint(photo: QPixmap | None = None, ref=it):
            ref.setIcon(QIcon(_render_collection_cover(kicker, title, palette or title, photo, size=size * 2)
                              .scaled(size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation)))

        paint()
        lst.addItem(it)
        if photo_url:
            self._load_thumb_async(photo_url, lambda pix: paint(pix))
        elif local_path:
            def job(pth=local_path):
                try:
                    return extract_embedded_cover_bytes(Path(pth))
                except Exception:
                    return b''

            def done(data, _e):
                if data:
                    img = QImage.fromData(data)
                    if not img.isNull():
                        paint(QPixmap.fromImage(img))

            self._run_bg(job, done)
        return it

    def refresh_radio(self):
        if not hasattr(self, 'radio_sections'):
            return
        d = self._home_data or {}
        hdr, lst = self.radio_sections['artists']
        lst.clear()
        for a in (d.get('artists') or [])[:14]:
            seeds = [t for t in (a.get('tracks') or []) if t.get('title')][:4]
            if seeds:
                self._radio_card(lst, a.get('name', ''), 'Estação do artista', {'kind': 'station', 'title': f"Rádio {a.get('name', '')}",
                                                                                'seeds': seeds, 'image': a.get('image', '')},
                                 kicker='Estação', photo_url=a.get('image', ''))
        if lst.count() == 0:
            for name, cnt in self.play_history.top_artists(12):
                seeds = [h for h in self.play_history.recent(200) if h['artist'].casefold().startswith(name.casefold())][:4]
                if seeds:
                    self._radio_card(lst, name, f'{cnt} reprodução(ões)', {'kind': 'station', 'title': f'Rádio {name}', 'seeds': seeds},
                                     kicker='Estação', local_path=next((h['path'] for h in seeds if h.get('path')), ''))
        hdr_t, lst_t = self.radio_sections['tracks']
        lst_t.clear()
        recent = self.play_history.recent(14)
        if len(recent) >= 3:
            self._radio_card(lst_t, 'Sua estação', 'Mistura do que você mais ouviu', {'kind': 'station', 'title': 'Sua estação',
                                                                                     'seeds': recent[:8]}, kicker='Rádio')
        for h in recent:
            self._radio_card(lst_t, h['title'], h['artist'], {'kind': 'station', 'title': f"Rádio de {h['title']}", 'seeds': [h]},
                             kicker='Rádio da faixa', photo_url=h.get('cover_url', ''),
                             local_path='' if h.get('cover_url') else h.get('path', ''))
        hdr_g, lst_g = self.radio_sections['genres']
        lst_g.clear()
        for label, slug, disp, pal in (('Eletrônica', 'eletronica', 'Eletrônica Global', 'Eletrônica'),
                                       ('Rock & Indie', 'rock_indie', 'Rock & Indie', 'Rock'),
                                       ('MPB & Brasil', 'mpb_brasil', 'MPB & Brasil', 'MPB & Brasil'),
                                       ('Lançamentos', 'lancamentos', 'Lançamentos TIDAL', 'Pop'),
                                       ('Top Mundo', 'top_mundo', 'Top Mundo', 'Hip-Hop'),
                                       ('Masters Hi-Res', 'hires', 'Masters Hi-Res', 'Jazz')):
            self._radio_card(lst_g, label, 'Curadoria TIDAL', {'kind': 'genre', 'slug': slug, 'title': disp}, kicker='Estilo', palette=pal)
        for key, (h_, l_) in self.radio_sections.items():
            h_.setVisible(l_.count() > 0)
            l_.setVisible(l_.count() > 0)
        if not read_tidal_token_info().get('token'):
            self.radio_sub.setText('Conecte o TIDAL para as estações tocarem: elas usam o rádio do TIDAL para achar faixas parecidas.')

    def _on_radio_card_clicked(self, item: QListWidgetItem):
        d = item.data(Qt.UserRole) or {}
        if d.get('kind') == 'genre':
            self._switch(TAB_EXPLORE)
            self.explore_load_curated(d['slug'], d['title'])
        elif d.get('kind') == 'station':
            self.start_radio(d.get('title', 'Rádio'), d.get('seeds') or [], d.get('image', ''))

    def start_radio(self, title: str, seeds: list[dict], image: str = '', autoplay: bool = True):
        """Inicia uma estação: rádio do TIDAL a partir das sementes; a lista cresce sozinha perto do fim."""
        info = read_tidal_token_info()
        tok, cc = info.get('token', ''), info.get('country_code', 'BR')
        if not tok:
            QMessageBox.information(self, APP, 'As estações usam o rádio do TIDAL. Conecte sua conta TIDAL primeiro.')
            return
        seeds = [dict(x) for x in seeds if x.get('title')]
        if not seeds:
            return
        self._radio_station = {'title': title, 'image': image, 'seen': []}
        self._radio_loading = True
        self.radio_sub.setText(f'Sintonizando {title}...')
        self._switch(TAB_EXPLORE)
        self.explore_status_lbl.setText(f'📻 Sintonizando {title}...')

        def task():
            return fetch_similar_tracks_for_seeds(seeds, tok, country_code=cc, limit=40)

        def done(tracks, err):
            self._radio_loading = False
            if err or not tracks:
                self.explore_status_lbl.setText(f'Não foi possível montar a estação: {err or "sem faixas parecidas"}')
                return
            for t in tracks:
                ex = self.library_index.find(t.get('title', ''), t.get('artist', ''), t.get('duration_s', 0), t.get('isrc', ''))
                if ex is not None:
                    t['local_path'] = str(ex.path)
            self._radio_station['seen'] = [dict(t) for t in tracks]
            self._populate_explore_table(tracks, hero_title=title, hero_badge='RÁDIO • NÃO PARA DE TOCAR', cover_url=image)
            self.explore_status_lbl.setText(f'📻 {title}: {len(tracks)} faixas. Mais faixas entram sozinhas quando a lista estiver acabando.')
            self.radio_sub.setText(f'Tocando agora: {title}')
            self._repeat_mode = True
            if hasattr(self, 'bottom_repeat_btn'):
                self.bottom_repeat_btn.setChecked(True)
            if autoplay:
                self._play_explore_row(0)

        self._run_bg(task, done)

    def _maybe_extend_radio(self):
        st = self._radio_station
        if not st or self._radio_loading or self._play_source != 'explore' or not hasattr(self, 'explore_table'):
            return
        n = self.explore_table.rowCount()
        if n == 0 or self.explore_table.currentRow() < n - 4:
            return
        info = read_tidal_token_info()
        tok, cc = info.get('token', ''), info.get('country_code', 'BR')
        if not tok:
            return
        seeds = []
        for r in range(max(0, n - 6), n):
            it = self.explore_table.item(r, 0)
            if it and it.data(Qt.UserRole):
                seeds.append(dict(it.data(Qt.UserRole)))
        if not seeds:
            return
        self._radio_loading = True
        seen = list(st.get('seen') or [])

        def task():
            return fetch_similar_tracks_for_seeds(seeds, tok, country_code=cc, limit=25, extra_exclude_tracks=seen)

        def done(tracks, err):
            self._radio_loading = False
            if err or not tracks or self._radio_station is not st:
                return
            st['seen'] = seen + [dict(t) for t in tracks]
            self._append_explore_rows(tracks)
            self.explore_status_lbl.setText(f"📻 {st['title']}: +{len(tracks)} faixas na estação.")

        self._run_bg(task, done)

    def _append_explore_rows(self, tracks: list[dict]):
        start = self.explore_table.rowCount()
        for k, tr in enumerate(tracks):
            ex = self.library_index.find(tr.get('title', ''), tr.get('artist', ''), tr.get('duration_s', 0), tr.get('isrc', ''))
            if ex is not None:
                tr['local_path'] = str(ex.path)
            r = start + k
            self.explore_table.insertRow(r)
            chk = QTableWidgetItem(f'{r + 1:02d}')
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            chk.setCheckState(Qt.Checked)
            chk.setData(Qt.UserRole, tr)
            self.explore_table.setItem(r, 0, chk)
            self.explore_table.setItem(r, 1, QTableWidgetItem(str(tr.get('title') or '')))
            self.explore_table.setItem(r, 2, QTableWidgetItem(str(tr.get('artist') or '')))
            self.explore_table.setItem(r, 3, QTableWidgetItem(str(tr.get('album') or '')))
            q_raw = str(tr.get('quality') or 'LOSSLESS')
            self.explore_table.setItem(r, 4, QTableWidgetItem('24-bit Hi-Res' if 'HI_RES' in q_raw.upper() else '16-bit FLAC'))

    def _record_play_history(self):
        cur = self._current_play_track or {}
        if cur.get('title'):
            try:
                self.play_history.record(cur)
            except OSError:
                pass

    def _make_home(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 4, 4, 18)
        lay.setSpacing(6)
        top = QHBoxLayout()
        txt = QVBoxLayout()
        self.home_greeting = QLabel('Início')
        self.home_greeting.setObjectName('headline')
        self.home_sub = QLabel('Sua música, do seu jeito.')
        self.home_sub.setObjectName('sub')
        txt.addWidget(self.home_greeting)
        txt.addWidget(self.home_sub)
        top.addLayout(txt, 1)
        self.home_spotify_btn = ZButton('Conectar Spotify')
        self.home_spotify_btn.setObjectName('primary')
        self.home_spotify_btn.setToolTip('Use sua conta Spotify para montar Mixes diários, artistas e playlists')
        self.home_spotify_btn.clicked.connect(self.connect_spotify)
        top.addWidget(self.home_spotify_btn)
        self.home_refresh_btn = ZButton('↻')
        self.home_refresh_btn.setObjectName('navcircle')
        self.home_refresh_btn.setToolTip('Atualizar o Início')
        self.home_refresh_btn.clicked.connect(lambda: self.refresh_home(force=True))
        top.addWidget(self.home_refresh_btn)
        lay.addLayout(top)

        self.home_sections: dict[str, tuple[QLabel, QListWidget]] = {}
        for key, title in (('mixes', 'Mixes diários'), ('recent', 'Tocadas recentemente'),
                           ('artists', 'Seus artistas mais ouvidos'), ('playlists', 'Suas playlists'),
                           ('added', 'Adicionados recentemente'), ('downloads', 'Downloads recentes')):
            hdr = QLabel(f'{title}  ›')
            hdr.setObjectName('hometitle')
            lst = QListWidget()
            lst.setObjectName('homerow')
            lst.setViewMode(QListWidget.IconMode)
            lst.setFlow(QListWidget.LeftToRight)
            lst.setWrapping(False)
            lst.setMovement(QListWidget.Static)
            lst.setIconSize(QSize(156, 156))
            lst.setGridSize(QSize(176, 214))
            lst.setFixedHeight(232)
            lst.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
            lst.setWordWrap(True)
            lst.setTextElideMode(Qt.ElideRight)
            lst.itemClicked.connect(self._on_home_card_clicked)
            lay.addWidget(hdr)
            lay.addWidget(lst)
            self.home_sections[key] = (hdr, lst)
        self.home_empty = QLabel('Toque músicas, baixe playlists ou conecte o Spotify para o Início ganhar vida.')
        self.home_empty.setObjectName('sub')
        self.home_empty.setWordWrap(True)
        lay.addWidget(self.home_empty)
        lay.addStretch()
        self.stack.addWidget(page)

    def _placeholder_cover(self, text: str, size: int = 156) -> QPixmap:
        pix = QPixmap(size, size)
        pix.fill(QColor('#171717'))
        p = QPainter(pix)
        p.setRenderHint(QPainter.Antialiasing)
        g = QLinearGradient(0, 0, size, size)
        g.setColorAt(0.0, QColor('#2a2310'))
        g.setColorAt(1.0, QColor('#0c0c0c'))
        p.fillRect(0, 0, size, size, g)
        p.setPen(QColor('#D4AF37'))
        f = p.font()
        f.setPointSize(int(size / 4))
        f.setBold(True)
        p.setFont(f)
        p.drawText(QRect(0, 0, size, size), Qt.AlignCenter, (text.strip()[:1] or '♪').upper())
        p.end()
        return pix

    def _home_card(self, lst: QListWidget, title: str, subtitle: str, payload: dict, image_url: str = '', local_path: str = ''):
        self._home_card_impl(lst, title, subtitle, payload, image_url, local_path)
        return lst.item(lst.count() - 1)

    def _home_card_impl(self, lst: QListWidget, title: str, subtitle: str, payload: dict, image_url: str = '', local_path: str = ''):
        it = QListWidgetItem(f'{title}\n{subtitle}' if subtitle else title)
        it.setData(Qt.UserRole, payload)
        it.setToolTip(f'{title}\n{subtitle}'.strip())
        it.setIcon(QIcon(self._placeholder_cover(title)))
        it.setTextAlignment(Qt.AlignLeft | Qt.AlignTop)
        lst.addItem(it)
        if image_url:
            self._load_thumb_async(image_url, lambda pix, ref=it: ref.setIcon(QIcon(
                pix.scaled(156, 156, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))))
        elif local_path:
            def job(pth=local_path):
                try:
                    return extract_embedded_cover_bytes(Path(pth))
                except Exception:
                    return b''

            def done(data, _e, ref=it):
                if data:
                    img = QImage.fromData(data)
                    if not img.isNull():
                        ref.setIcon(QIcon(QPixmap.fromImage(img).scaled(156, 156, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)))

            self._run_bg(job, done)
    # (o item é devolvido para quem quiser trocar a capa, ex.: Mixes diários)

    def refresh_home(self, force: bool = False):
        if not hasattr(self, 'home_sections'):
            return
        hour = datetime.now().hour
        greet = 'Bom dia' if 5 <= hour < 12 else ('Boa tarde' if 12 <= hour < 18 else 'Boa noite')
        name = str((self._home_data.get('me') or {}).get('display_name') or '')
        self.home_greeting.setText(f'{greet}, {name.split()[0]}' if name else greet)
        self.home_spotify_btn.setText('Spotify conectado ✓' if self.spotify.connected else 'Conectar Spotify')
        self.home_spotify_btn.setObjectName('chip' if self.spotify.connected else 'primary')
        self.home_spotify_btn.style().unpolish(self.home_spotify_btn)
        self.home_spotify_btn.style().polish(self.home_spotify_btn)
        self._render_home_local()
        cache_f = app_data() / 'home_spotify.json'
        if not self._home_data and cache_f.is_file() and self.spotify.connected:
            try:
                self._home_data = json.loads(cache_f.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                self._home_data = {}
        self._render_home_spotify()
        stale = time.time() - float(self._home_data.get('ts', 0) or 0) > 6 * 3600
        if self.spotify.connected and (force or stale) and not self._home_loading:
            self._home_loading = True
            _set_busy(self.home_refresh_btn, True)
            self.home_sub.setText('Atualizando com a sua conta Spotify...')
            sp = self.spotify

            def task():
                data = {'ts': time.time(), 'me': sp.me()}
                artists = sp.top_artists('short_term', 20) + sp.top_artists('medium_term', 20)
                seen, uniq = set(), []
                for a in artists:
                    if a.get('id') not in seen:
                        seen.add(a.get('id'))
                        uniq.append(a)
                user_tracks = sp.top_tracks('short_term', 50) + sp.top_tracks('medium_term', 50) + sp.saved_tracks(50)
                market = str((data['me'] or {}).get('country') or 'BR')
                pops = {}
                for a in uniq[:14]:
                    try:
                        pops[a['id']] = sp.artist_top_tracks(a['id'], market=market)
                    except Exception:
                        pops[a['id']] = []
                data['mixes'] = build_daily_mixes(uniq, user_tracks, {k: list(v) for k, v in pops.items()})
                data['artists'] = [{'id': a.get('id'), 'name': a.get('name'), 'image': ((a.get('images') or [{}])[0]).get('url', ''),
                                    'tracks': pops.get(a.get('id'), [])} for a in uniq[:16]]
                data['playlists'] = sp.playlists(30)
                return data

            def done(data, err):
                self._home_loading = False
                _set_busy(self.home_refresh_btn, False)
                if err or not data:
                    self.home_sub.setText(f'Não foi possível atualizar pelo Spotify: {err}')
                    return
                self._home_data = data
                try:
                    cache_f.parent.mkdir(parents=True, exist_ok=True)
                    cache_f.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
                except OSError:
                    pass
                self.refresh_home(force=False)

            self._run_bg(task, done)
        elif not self._home_loading:
            self.home_sub.setText(datetime.now().strftime('%d/%m') + ' • sua música, do seu jeito.')

    def _render_home_local(self):
        hdr, lst = self.home_sections['recent']
        lst.clear()
        for h in self.play_history.recent(20):
            self._home_card(lst, h['title'], h['artist'], {'kind': 'history', **h}, image_url=h.get('cover_url', ''),
                            local_path=h.get('path', '') if not h.get('cover_url') else '')
        hdr_a, lst_a = self.home_sections['added']
        lst_a.clear()
        albums: dict[tuple, tuple[int, str, str]] = {}
        idx = self.library_index
        for p_str, e in idx.entries.items():
            mtime = idx._stamps.get(p_str, (0, 0))[1]
            key = ((e.album or Path(p_str).parent.name).casefold(), (e.artist or '').casefold())
            if key not in albums or mtime > albums[key][0]:
                albums[key] = (mtime, p_str, e.album or Path(p_str).parent.name)
        for _k, (mtime, p_str, alb) in sorted(albums.items(), key=lambda kv: -kv[1][0])[:16]:
            e = idx.entries.get(p_str)
            self._home_card(lst_a, alb, e.artist if e else '', {'kind': 'album', 'album': alb, 'path': p_str}, local_path=p_str)
        hdr_d, lst_d = self.home_sections['downloads']
        lst_d.clear()
        try:
            hist = load_download_history()
        except Exception:
            hist = []
        for h in list(reversed(hist))[:14]:
            ttl = str(h.get('title') or h.get('name') or h.get('url') or 'Download')
            sub = f"{h.get('service') or h.get('svc') or ''} • {h.get('files') or h.get('count') or ''} faixa(s)".strip(' •')
            self._home_card(lst_d, ttl[:60], sub, {'kind': 'download'})
        for key in ('recent', 'added', 'downloads'):
            h_, l_ = self.home_sections[key]
            h_.setVisible(l_.count() > 0)
            l_.setVisible(l_.count() > 0)
        self._update_home_empty()

    def _render_home_spotify(self):
        d = self._home_data or {}
        hdr, lst = self.home_sections['mixes']
        lst.clear()
        for m in d.get('mixes', []) or []:
            genre = str(m.get('subtitle', '')).split(' • ')[0]
            it = self._home_card(lst, m['name'], m.get('subtitle', ''), {'kind': 'tracks', 'title': m['name'], 'tracks': m.get('tracks', []),
                                                                          'image': m.get('image', '')})
            num = m['name'].split()[-1]
            it.setIcon(QIcon(_render_collection_cover('Mix diário', num if num.isdigit() else m['name'], genre, size=156 * 2)
                             .scaled(156, 156, Qt.KeepAspectRatio, Qt.SmoothTransformation)))
        if not self.spotify.connected:
            it = QListWidgetItem('Conecte o Spotify\npara ganhar Mixes diários')
            it.setIcon(QIcon(self._placeholder_cover('S')))
            it.setData(Qt.UserRole, {'kind': 'connect_spotify'})
            lst.addItem(it)
        hdr_a, lst_a = self.home_sections['artists']
        lst_a.clear()
        for a in d.get('artists', []) or []:
            self._home_card(lst_a, a.get('name', ''), 'Artista', {'kind': 'tracks', 'title': f"Essenciais de {a.get('name', '')}",
                                                                 'tracks': a.get('tracks', []), 'image': a.get('image', '')},
                            image_url=a.get('image', ''))
        if lst_a.count() == 0:
            for name, cnt in self.play_history.top_artists(12):
                self._home_card(lst_a, name, f'{cnt} reprodução(ões)', {'kind': 'artist_local', 'artist': name})
        hdr_p, lst_p = self.home_sections['playlists']
        lst_p.clear()
        for pl in d.get('playlists', []) or []:
            self._home_card(lst_p, pl.get('name', ''), f"{pl.get('count', 0)} músicas", {'kind': 'spotify_playlist', **pl},
                            image_url=pl.get('image', ''))
        for key in ('mixes', 'artists', 'playlists'):
            h_, l_ = self.home_sections[key]
            h_.setVisible(l_.count() > 0)
            l_.setVisible(l_.count() > 0)
        self._update_home_empty()

    def _update_home_empty(self):
        any_vis = any(l_.count() > 0 for _h, l_ in self.home_sections.values())
        self.home_empty.setVisible(not any_vis)

    def _on_home_card_clicked(self, item: QListWidgetItem):
        d = item.data(Qt.UserRole) or {}
        kind = d.get('kind')
        if kind == 'connect_spotify':
            self.connect_spotify()
        elif kind == 'history':
            pth = str(d.get('path') or '')
            if pth and Path(pth).is_file():
                self._play_local_file(Path(pth), title=d.get('title', ''), artist=d.get('artist', ''))
            else:
                self._open_track_collection(d.get('title', ''), [d], '')
        elif kind == 'album':
            self._set_library_group_filter('album', str(d.get('album') or ''))
        elif kind == 'artist_local':
            self._set_library_group_filter('artist', str(d.get('artist') or ''))
        elif kind == 'download':
            self._switch(TAB_HISTORY)
        elif kind == 'tracks':
            self._open_track_collection(d.get('title', ''), d.get('tracks', []), d.get('image', ''))
        elif kind == 'spotify_playlist':
            title = d.get('name', 'Playlist')
            self.home_sub.setText(f'Abrindo {title}...')
            pid = d.get('id')

            def done_pl(tr, err):
                if err:
                    self.home_sub.setText(f'Não foi possível abrir a playlist: {err}')
                else:
                    self._open_track_collection(title, tr or [], d.get('image', ''))

            self._run_bg(lambda: self.spotify.playlist_tracks(pid), done_pl)

    def _open_track_collection(self, title: str, tracks: list[dict], image: str):
        """Mostra uma lista de faixas (mix, artista, playlist) no Explorar: toca da biblioteca quando já existe,
        senão pela versão equivalente no TIDAL; dá para baixar o que faltar com um clique."""
        tracks = [dict(t) for t in tracks if t.get('title')]
        if not tracks:
            QMessageBox.information(self, APP, 'Nada para mostrar aqui ainda.')
            return
        for t in tracks:
            ex = self.library_index.find(t.get('title', ''), t.get('artist', ''), t.get('duration_s', 0), t.get('isrc', ''))
            if ex is not None:
                t['local_path'] = str(ex.path)
                t['quality'] = ex.quality_text()
        info = read_tidal_token_info()
        tok, cc = info.get('token', ''), info.get('country_code', 'BR')
        self._switch(TAB_EXPLORE)
        badge = 'MIX • FEITO COM O SEU GOSTO'
        if not tok:
            playable = [t for t in tracks if t.get('local_path')]
            self._populate_explore_table(playable or tracks, hero_title=title, hero_badge=badge, cover_url=image)
            self.explore_status_lbl.setText(f'{len(playable)} de {len(tracks)} já estão na sua biblioteca. '
                                            'Conecte o TIDAL para ouvir e baixar o resto.')
            return
        self._populate_explore_table(tracks, hero_title=title, hero_badge=badge, cover_url=image)
        self.explore_status_lbl.setText(f'Procurando {len(tracks)} faixa(s) no TIDAL (as que você já tem tocam da biblioteca)...')
        todo = [t for t in tracks if not t.get('local_path')]

        def task():
            matched, _n = match_tracks_to_tidal_flac(todo, tok, cc) if todo else ([], 0)
            return matched

        def done(matched, err):
            if err:
                self.explore_status_lbl.setText(f'Busca no TIDAL falhou: {err}')
                return
            m_iter = iter(matched or [])
            merged = []
            for t in tracks:
                if t.get('local_path'):
                    merged.append(t)
                else:
                    mt = next(m_iter, None)
                    if mt and 'tidal.com/track/' in str(mt.get('url') or ''):
                        merged.append(mt)
            self._populate_explore_table(merged, hero_title=title, hero_badge=badge, cover_url=image)
            local_n = sum(1 for t in merged if t.get('local_path'))
            self.explore_status_lbl.setText(f'{len(merged)} faixa(s) prontas • {local_n} da sua biblioteca • '
                                            f'{len(tracks) - len(merged)} sem equivalente. Duplo clique toca.')

        self._run_bg(task, done)

    def connect_spotify(self):
        cid = str(self.settings.value('spotifyClientId', '') or '').strip()
        if self.spotify.connected:
            ans = QMessageBox.question(self, APP, 'Spotify já está conectado. Deseja desconectar esta conta?')
            if ans == QMessageBox.Yes:
                self.spotify.logout()
                self._home_data = {}
                try:
                    (app_data() / 'home_spotify.json').unlink()
                except OSError:
                    pass
                self.refresh_home()
            return
        if not cid:
            cid, ok = QInputDialog.getText(
                self, 'Conectar Spotify',
                'Para usar sua conta Spotify pela API oficial:\n'
                '1. Abra developer.spotify.com/dashboard e crie um app (gratuito).\n'
                '2. Em Redirect URIs cadastre: http://127.0.0.1:43821/callback\n'
                '3. Marque "Web API", salve e copie o Client ID.\n\nCole o Client ID aqui:')
            cid = (cid or '').strip()
            if not ok or not cid:
                return
            self.settings.setValue('spotifyClientId', cid)
        self.spotify.client_id = cid
        verifier, challenge = pkce_pair()
        state = secrets.token_urlsafe(12)
        QDesktopServices.openUrl(QUrl(authorize_url(cid, challenge, state)))
        self.home_sub.setText('Conclua o login do Spotify no navegador...')
        _set_busy(self.home_spotify_btn, True, 'Aguardando login')

        def task():
            code = wait_for_callback(state)
            self.spotify.exchange_code(code, verifier)
            return True

        def done(ok, err):
            _set_busy(self.home_spotify_btn, False)
            if err or not ok:
                self.home_sub.setText(f'Spotify não conectado: {err}')
                return
            self.refresh_home(force=True)

        self._run_bg(task, done)

    def refresh_library_index(self):
        """Atualiza em segundo plano o índice usado para não baixar o que já existe (só lê o que mudou)."""
        if self._lib_index_running or getattr(self, 'shutting_down', False):
            return
        self._lib_index_running = True
        roots = [Path(self.base)]
        cache_path = app_data() / 'library_index.json'

        def task():
            t0 = time.perf_counter()
            idx = LibraryIndex(cache_path)
            stats = idx.refresh(roots)
            idx.save()
            log_perf('LIB_INDEX', ms=int((time.perf_counter() - t0) * 1000), **stats)
            return idx

        def done(idx, err):
            self._lib_index_running = False
            if idx is not None and not err:
                self.library_index = idx
                if self.stack.currentIndex() == TAB_HOME:
                    self._render_home_local()

        self._run_bg(task, done)

    def _filter_existing_tracks(self, tracks: list[dict], user_quality: str, title: str) -> tuple[set[int], int]:
        """Confere cada faixa contra a biblioteca. Retorna (índices a NÃO baixar, nº de upgrades mantidos)."""
        plan = plan_downloads(tracks, self.library_index, user_quality)
        have = [d for d in plan if d.action == 'skip']
        better = [d for d in plan if d.action == 'upgrade']
        if not have and not better:
            return set(), 0
        skip_idx = {d.index for d in have}
        take_upgrades = True
        interactive = QApplication.platformName() != 'offscreen' and '--verify-frozen-tidal' not in sys.argv
        if interactive:
            dlg = QDialog(self)
            dlg.setWindowTitle('Já na sua biblioteca')
            dlg.resize(760, 520)
            lay = QVBoxLayout(dlg)
            head = QLabel(f'<b>{title}</b>: {len(have)} faixa(s) já estão na biblioteca em qualidade igual ou melhor e '
                          f'não serão baixadas de novo.' + (f' {len(better)} existe(m) só em qualidade inferior.' if better else ''))
            head.setWordWrap(True)
            lay.addWidget(head)
            lst = QListWidget()
            for d in have + better:
                tag = '✔ já tenho' if d.action == 'skip' else '⬆ upgrade'
                it = QListWidgetItem(f'{tag}  •  {d.track.get("artist") or ""} — {d.track.get("title") or d.track.get("name") or ""}'
                                     f'   →   {d.existing.quality_text()}  •  {d.existing.path.name}')
                it.setToolTip(str(d.existing.path))
                it.setData(Qt.UserRole, str(d.existing.path))
                lst.addItem(it)
            lst.itemDoubleClicked.connect(lambda it: self._play_local_file(Path(it.data(Qt.UserRole))))
            lay.addWidget(lst, stretch=1)
            hint = QLabel('Duplo clique toca o arquivo que você já tem.')
            hint.setObjectName('sub')
            lay.addWidget(hint)
            up_chk = ZCheckBox(f'Baixar a versão melhor das {len(better)} faixa(s) em qualidade inferior')
            up_chk.setChecked(True)
            up_chk.setVisible(bool(better))
            lay.addWidget(up_chk)
            row = QHBoxLayout()
            row.addStretch()
            b_all = ZButton('Baixar tudo mesmo assim')
            b_all.setToolTip('Baixa de novo inclusive o que você já tem (os arquivos atuais não são apagados)')
            b_ok = ZButton('Pular as que já tenho')
            b_ok.setObjectName('primary')
            b_ok.setDefault(True)
            row.addWidget(b_all)
            row.addWidget(b_ok)
            lay.addLayout(row)
            choice = {'all': False}
            b_all.clicked.connect(lambda: (choice.__setitem__('all', True), dlg.accept()))
            b_ok.clicked.connect(dlg.accept)
            if dlg.exec() != QDialog.Accepted:
                return skip_idx, len(better)
            if choice['all']:
                return set(), 0
            take_upgrades = up_chk.isChecked()
        if not take_upgrades:
            skip_idx |= {d.index for d in better}
        return skip_idx, (len(better) if take_upgrades else 0)

    def _play_local_file(self, p: Path, title: str = '', artist: str = ''):
        if not p.is_file():
            return
        tag_artist, _alb = track_artist_album(p)
        artist = artist or tag_artist
        title = title or p.stem
        self._play_source = 'library'
        self._current_play_track = {'title': title, 'artist': artist, 'path': str(p), 'orig_path': str(p)}
        self._lyrics_loaded_track_key = ''
        self.bottom_title.setText(title)
        self.bottom_sub.setText(artist or p.parent.name)
        self._last_cover_path = str(p)
        self._update_cover_visuals(p, title=title, artist=artist, meta_line=p.suffix.lstrip('.').upper())
        if self.stack.currentIndex() == TAB_NOW_PLAYING and self._np_active_mode:
            self._load_np_content(self._np_active_mode)
        self.player.setSource(QUrl.fromLocalFile(str(p)))
        self.player.play()

    def _prepare_lyrics_extras(self, key: str):
        view = self.np_lyrics_view
        lines = view.line_texts()
        need_rom = needs_romanization(lines)
        self.np_romaji_btn.setVisible(need_rom)
        if need_rom:
            req = self._lyrics_req_id
            self._run_bg(lambda: [romanize(t) for t in lines],
                         lambda rom, err: (view.set_extras(romaji=rom) if (not err and rom and req == self._lyrics_req_id) else None))
        cached = self.lyrics_cache.get_field(key, 'translation_pt') if key else None
        if isinstance(cached, list) and len(cached) == len(lines):
            view.set_extras(transl=cached)
        if self.np_transl_btn.isChecked():
            self._toggle_lyrics_translation(True)

    def _ai_config(self) -> tuple[str, str, str]:
        base = str(self.settings.value('aiBase', 'https://api.openai.com/v1') or '')
        model = str(self.settings.value('aiModel', 'gpt-4o-mini') or '')
        key = ''
        try:
            import keyring
            key = keyring.get_password(APP_ID, 'ai_api_key') or ''
        except Exception:
            key = ''
        return base, model, key

    def open_ai_settings(self) -> bool:
        base, model, key = self._ai_config()
        dlg = QDialog(self)
        dlg.setWindowTitle('Tradução de letras com IA')
        form = QFormLayout(dlg)
        note = QLabel('Funciona com qualquer serviço compatível com OpenAI: OpenAI, OpenRouter, Groq ou um modelo local '
                      '(Ollama: http://localhost:11434/v1). A chave fica guardada no Cofre do Windows.')
        note.setWordWrap(True)
        note.setObjectName('sub')
        form.addRow(note)
        e_base = QLineEdit(base)
        e_model = QLineEdit(model)
        e_key = QLineEdit(key)
        e_key.setEchoMode(QLineEdit.Password)
        form.addRow('Endereço da API', e_base)
        form.addRow('Modelo', e_model)
        form.addRow('Chave', e_key)
        row = QHBoxLayout()
        ok = ZButton('Salvar')
        ok.setObjectName('primary')
        ok.clicked.connect(dlg.accept)
        cancel = ZButton('Cancelar')
        cancel.clicked.connect(dlg.reject)
        row.addStretch()
        row.addWidget(cancel)
        row.addWidget(ok)
        form.addRow(row)
        if dlg.exec() != QDialog.Accepted:
            return False
        self.settings.setValue('aiBase', e_base.text().strip())
        self.settings.setValue('aiModel', e_model.text().strip())
        try:
            import keyring
            keyring.set_password(APP_ID, 'ai_api_key', e_key.text().strip())
        except Exception as exc:
            QMessageBox.warning(self, APP, f'Não foi possível guardar a chave no cofre do sistema: {exc}')
            return False
        return bool(e_key.text().strip() or 'localhost' in e_base.text() or '127.0.0.1' in e_base.text())

    def _toggle_lyrics_translation(self, on: bool):
        view = self.np_lyrics_view
        if not on:
            view.set_show(transl=False)
            return
        lines = view.line_texts()
        key = getattr(self, '_lyrics_key', '')
        if view._transl and len(view._transl) == len(lines) and any(view._transl):
            view.set_show(transl=True)
            return
        base, model, api_key = self._ai_config()
        local_ai = 'localhost' in base or '127.0.0.1' in base
        if not (api_key or local_ai):
            if not self.open_ai_settings():
                self.np_transl_btn.blockSignals(True)
                self.np_transl_btn.setChecked(False)
                self.np_transl_btn.blockSignals(False)
                return
            base, model, api_key = self._ai_config()
        clean = [t if t != '♪' else '' for t in lines]
        _set_busy(self.np_transl_btn, True, 'Traduzindo')
        req = self._lyrics_req_id

        def task():
            idx = [i for i, t in enumerate(clean) if t.strip()]
            got = translate_lines([clean[i] for i in idx], base, api_key, model)
            full = [''] * len(clean)
            for i, tr in zip(idx, got):
                full[i] = tr
            return full

        def done(full, err):
            _set_busy(self.np_transl_btn, False)
            self.np_transl_btn.setChecked(not err)
            if err or not full:
                self._log(redact_secrets(f'Tradução indisponível: {err}'))
                return
            if key:
                self.lyrics_cache.set_field(key, 'translation_pt', full)
            if req == self._lyrics_req_id:
                view.set_extras(transl=full)
                view.set_show(transl=True)

        self._run_bg(task, done)

    def open_lyrics_card(self):
        """Cartão de letra (imagem 1080x1350) com capa desfocada, trecho escolhido e marca Zero Music."""
        lines = [t for t in self.np_lyrics_view.line_texts() if t and t != '♪']
        if not lines:
            QMessageBox.information(self, APP, 'Abra uma música com letra para criar o cartão.')
            return
        dlg = QDialog(self)
        dlg.setWindowTitle('Cartão de letra')
        dlg.resize(520, 560)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel('Escolha até 6 linhas:'))
        lst = QListWidget()
        start = max(0, self.np_lyrics_view._active_idx)
        for i, t in enumerate(lines):
            it = QListWidgetItem(t)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if start <= i < start + 3 else Qt.Unchecked)
            lst.addItem(it)
        lay.addWidget(lst, 1)
        row = QHBoxLayout()
        b_copy = ZButton('Copiar imagem')
        b_save = ZButton('Salvar PNG...')
        b_save.setObjectName('primary')
        row.addStretch()
        row.addWidget(b_copy)
        row.addWidget(b_save)
        lay.addLayout(row)

        def render() -> QImage:
            chosen = [lst.item(i).text() for i in range(lst.count()) if lst.item(i).checkState() == Qt.Checked][:6]
            return self._render_lyrics_card(chosen or lines[start:start + 3])

        def copy_img():
            QApplication.clipboard().setImage(render())
            b_copy.setText('Copiada ✓')

        def save_img():
            cur = self._current_play_track or {}
            default = str(Path.home() / f"{cur.get('artist', 'Zero Music')} - {cur.get('title', 'Letra')}.png")
            fn, _ = QFileDialog.getSaveFileName(dlg, 'Salvar cartão', default, 'Imagem PNG (*.png)')
            if fn:
                render().save(fn, 'PNG')
                dlg.accept()

        b_copy.clicked.connect(copy_img)
        b_save.clicked.connect(save_img)
        dlg.exec()

    def _render_lyrics_card(self, chosen: list[str]) -> QImage:
        w, h = 1080, 1350
        img = QImage(w, h, QImage.Format_ARGB32)
        img.fill(QColor('#080808'))
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        cover = self.np_cover_lbl.pixmap() if hasattr(self, 'np_cover_lbl') else QPixmap()
        if cover is not None and not cover.isNull():
            blur = cover.toImage().scaled(24, 30, Qt.IgnoreAspectRatio, Qt.SmoothTransformation).scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            p.setOpacity(0.55)
            p.drawImage(0, 0, blur)
            p.setOpacity(1.0)
        shade = QLinearGradient(0, 0, 0, h)
        shade.setColorAt(0, QColor(8, 8, 8, 110))
        shade.setColorAt(1, QColor(8, 8, 8, 235))
        p.fillRect(0, 0, w, h, shade)
        cur = self._current_play_track or {}
        if cover is not None and not cover.isNull():
            p.drawPixmap(QRect(90, 110, 180, 180), cover.scaled(180, 180, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))
        f = p.font()
        f.setFamily('Segoe UI')
        f.setBold(True)
        f.setPointSize(30)
        p.setFont(f)
        p.setPen(QColor('#F2F0E8'))
        p.drawText(QRect(300, 130, 700, 70), Qt.AlignLeft | Qt.AlignVCenter | Qt.TextSingleLine,
                   p.fontMetrics().elidedText(str(cur.get('title') or ''), Qt.ElideRight, 700))
        f.setBold(False)
        f.setPointSize(22)
        p.setFont(f)
        p.setPen(QColor('#929292'))
        p.drawText(QRect(300, 205, 700, 60), Qt.AlignLeft | Qt.AlignVCenter | Qt.TextSingleLine,
                   p.fontMetrics().elidedText(str(cur.get('artist') or ''), Qt.ElideRight, 700))
        f.setBold(True)
        f.setPointSize(40)
        p.setFont(f)
        y = 380
        for i, line in enumerate(chosen):
            p.setPen(QColor('#D4AF37') if i == 0 else QColor('#F2F0E8'))
            rect = p.boundingRect(QRect(90, y, 900, 400), Qt.TextWordWrap, line)
            p.drawText(QRect(90, y, 900, rect.height()), Qt.TextWordWrap, line)
            y += rect.height() + 26
            if y > h - 220:
                break
        p.drawPixmap(90, h - 150, _make_brand_mark(56).scaled(56, 56, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        f.setPointSize(22)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor('#F2F0E8'))
        p.drawText(QRect(160, h - 150, 500, 56), Qt.AlignVCenter | Qt.AlignLeft, 'ZERO MUSIC')
        p.end()
        return img

    def _on_lyrics_offset_changed(self, offset_ms: int):
        if hasattr(self, 'np_sync_lbl'):
            self.np_sync_lbl.setText(format_offset(offset_ms))
        key = getattr(self, '_lyrics_key', '')
        if key:
            try:
                self.lyrics_cache.set_offset(key, offset_ms)
            except OSError:
                pass

    def _load_np_content(self, mode: str):
        if not hasattr(self, 'np_drawer'):
            return
        t0 = time.perf_counter()
        cur = dict(self._current_play_track or {})
        self._lyrics_req_id += 1
        req_id = self._lyrics_req_id
        self._lyrics_loaded_track_key = self._current_track_key()
        self.np_drawer.setStyleSheet('QFrame#npdrawer { background: transparent; border: none; }')
        if hasattr(self, 'np_drawer_hdr'):
            self.np_drawer_hdr.setVisible(mode != 'lyrics')
        if hasattr(self, 'np_credits_scroll'):
            self.np_credits_scroll.setVisible(mode == 'credits')
        if hasattr(self, 'np_radio_card'):
            self.np_radio_card.setVisible(mode == 'similar')
        self.np_lyrics_view.setVisible(mode == 'lyrics')
        if hasattr(self, 'np_sync_bar'):
            self.np_sync_bar.setVisible(False)
        self.np_similar_list.setVisible(mode == 'similar')
        self.np_drawer_dl_btn.setVisible(mode == 'similar')

        if mode == 'credits':
            self.np_drawer_title.setText('Créditos da Faixa')
            self.np_credits_lbl.setText('Carregando créditos...')

            def format_credits(meta: dict) -> str:
                if not meta:
                    return 'Nenhum crédito encontrado para esta faixa.'
                rows = [
                    f'<div style="font-size:18px;font-weight:800;margin-bottom:8px;">{meta.get("title") or cur.get("title") or ""}</div>',
                    f'<div style="color:#d4d4d8;margin-bottom:14px;">{meta.get("artist") or cur.get("artist") or ""}</div>',
                ]
                for lbl_k, val_k in (
                    ('Álbum', meta.get('album')),
                    ('Lançamento', meta.get('release_date')),
                    ('Qualidade', meta.get('audio_quality')),
                    ('ISRC', meta.get('isrc')),
                    ('Direitos', meta.get('copyright')),
                ):
                    if val_k:
                        rows.append(f'<div style="margin:6px 0;"><b style="color:#D4AF37;">{lbl_k}:</b> {val_k}</div>')
                if meta.get('credits'):
                    rows.append('<hr style="border:0;border-top:1px solid rgba(255,255,255,0.12);margin:12px 0;">')
                    rows.append('<div style="font-weight:800;margin-bottom:6px;color:#ffffff;">CONTRIBUINTES & FICHA TÉCNICA</div>')
                    for role, names in meta['credits']:
                        rows.append(f'<div style="margin:5px 0;"><b>{role}:</b> {", ".join(names)}</div>')
                return ''.join(rows)

            orig_p = Path(cur.get('orig_path') or cur.get('path') or '')
            if orig_p.is_file():
                local_meta = extract_local_track_credits(orig_p)
                self.np_credits_lbl.setText(format_credits(local_meta))
                log_perf('LYRICS_LOAD', mode='credits', source='local', ms=int((time.perf_counter() - t0) * 1000))
                return
            info = read_tidal_token_info()
            tok, cc = info.get('token', ''), info.get('country_code', 'BR')
            tid = _tidal_track_id(cur)
            if tid and tok:
                self._run_bg(
                    lambda: fetch_tidal_track_credits(tid, tok, cc),
                    lambda res, _e: (
                        self.np_credits_lbl.setText(format_credits(res or {}))
                        if req_id == self._lyrics_req_id and self._np_active_mode == 'credits' else None
                    ),
                )
            else:
                self.np_credits_lbl.setText('Toque uma música local ou conecte o Token TIDAL para consultar créditos.')
            return

        if mode == 'lyrics':
            self.np_lyrics_view.set_lyrics('Carregando letra...')
            path_s = cur.get('orig_path') or cur.get('path') or ''
            tid = _tidal_track_id(cur)
            try:
                dur_s = int((self.player.duration() or 0) / 1000)
            except Exception:
                dur_s = 0
            lyr_key = track_cache_key(str(cur.get('title') or Path(path_s).stem if path_s else cur.get('title') or ''),
                                      str(cur.get('artist') or ''), dur_s, tid)
            self._lyrics_key = lyr_key
            saved_offset = self.lyrics_cache.get_offset(lyr_key)

            def show_lyrics(txt: str, source: str) -> None:
                self.np_lyrics_view.set_lyrics(txt or 'Letra não disponível para esta faixa.', user_offset_ms=saved_offset)
                self.np_lyrics_view.set_playing(self.player.playbackState() == QMediaPlayer.PlayingState, self.player.position())
                self.np_lyrics_view.update_position(self.player.position())
                if hasattr(self, 'np_sync_bar'):
                    self.np_sync_bar.setVisible(bool(self.np_lyrics_view.line_texts()))
                    self.np_sync_lbl.setText(format_offset(saved_offset))
                self._prepare_lyrics_extras(lyr_key)
                log_perf('LYRICS_LOAD', mode='lyrics', source=source, has=int(bool(txt)),
                         synced=int(self.np_lyrics_view.is_synced()), ms=int((time.perf_counter() - t0) * 1000))

            plain_fallback = ''
            if path_s and Path(path_s).is_file():
                p = Path(path_s)
                lrc = p.with_suffix('.lrc')
                if lrc.is_file():
                    show_lyrics(lrc.read_text(encoding='utf-8', errors='replace'), 'lrc')
                    return
            cached = self.lyrics_cache.get(lyr_key)
            if cached:
                show_lyrics(cached, 'cache')
                return
            if path_s and Path(path_s).is_file():
                try:
                    from mutagen import File as _MFile
                    mf = _MFile(Path(path_s))
                    if mf and mf.tags:
                        for k in ('LYRICS', 'lyrics', 'UNSYNCEDLYRICS', '©lyr'):
                            v = mf.tags.get(k)
                            txt = v[0] if isinstance(v, list) and v else (v if isinstance(v, str) else '')
                            if txt and str(txt).strip():
                                if parse_lyrics(str(txt)).synced:
                                    show_lyrics(str(txt).strip(), 'tags')
                                    return
                                plain_fallback = plain_fallback or str(txt).strip()
                except Exception:
                    pass
            info = read_tidal_token_info()
            tok, cc = info.get('token', ''), info.get('country_code', 'BR')

            def apply_lyr(txt):
                if req_id != self._lyrics_req_id or getattr(self, '_np_active_mode', '') != 'lyrics':
                    return
                show_lyrics(txt or plain_fallback, 'online' if txt else ('tags' if plain_fallback else 'none'))

            if cur.get('title') or tid:
                def task_online_lyr():
                    txt = fetch_lyrics_online(str(cur.get('title') or ''), str(cur.get('artist') or ''), track_id=tid,
                                              tidal_token=tok, country_code=cc, duration_s=dur_s)
                    if txt:
                        self.lyrics_cache.put(lyr_key, txt, 'online')
                        if path_s and Path(path_s).is_file():
                            try:
                                Path(path_s).with_suffix('.lrc').write_text(txt + '\n', encoding='utf-8')
                            except OSError:
                                pass
                    return txt

                self._run_bg(task_online_lyr, lambda txt, _e: apply_lyr(txt))
                return
            show_lyrics(plain_fallback, 'tags' if plain_fallback else 'none')
        else:
            self.np_drawer_title.setText('Músicas sugeridas')
            if hasattr(self, 'np_radio_title'):
                self.np_radio_title.setText(f"Música e Rádio • {cur.get('title') or 'Estação'}")
                self.np_radio_sub.setText(f"Rádio de {cur.get('artist') or 'Artistas'} • zero faixas repetidas")
            self.np_similar_list.clear()
            info = read_tidal_token_info()
            tok, cc = info.get('token', ''), info.get('country_code', 'BR')
            if not tok or not cur.get('title'):
                self.np_similar_list.addItem('Toque uma música e conecte o Token TIDAL.')
                return
            self.np_similar_list.addItem('Carregando músicas e rádio semelhantes...')

            def task_sim():
                exclude_all = self._all_known_exclude_tracks(extra=[cur])
                return fetch_similar_tracks_for_seeds([cur], tok, country_code=cc, limit=18, extra_exclude_tracks=exclude_all)

            def done_sim(items, err):
                if req_id != self._lyrics_req_id or getattr(self, '_np_active_mode', '') != 'similar':
                    return
                self.np_similar_list.clear()
                if err or not items:
                    self.np_similar_list.addItem('Nenhuma música nova encontrada.')
                    return
                self._populate_np_similar_items(items)
                log_perf('LYRICS_LOAD', mode='similar', count=len(items), ms=int((time.perf_counter() - t0) * 1000))

            self._run_bg(task_sim, done_sim)

    def _on_np_similar_double_clicked(self, item: QListWidgetItem):
        tr = item.data(Qt.UserRole)
        if not isinstance(tr, dict) or not tr.get('url'):
            return
        tid = str(tr['url']).rstrip('/').split('/')[-1].split('?')[0]
        info = read_tidal_token_info()
        tok, cc = info.get('token', ''), info.get('country_code', 'BR')
        if not tok or not tid.isdigit():
            return
        self._current_play_track = dict(tr)
        self._lyrics_loaded_track_key = ''
        self._stream_req_id += 1
        req_id = self._stream_req_id

        def done_sim_play(res, _e):
            if req_id != self._stream_req_id or not res:
                return
            self.player.setSource(QUrl(res[0]))
            self.player.play()
            self.bottom_title.setText(str(tr.get('title') or ''))
            self.bottom_sub.setText(str(tr.get('artist', '') or ''))
            self.bottom_quality_pill.setText('16-bit 44.1 kHz FLAC' if res[1] in ('LOSSLESS', 'HI_RES_LOSSLESS') else res[1])
            self._apply_pixmap_visuals(
                self._thumb_cache.get(str(tr.get('cover_url') or ''), QPixmap()),
                title=str(tr.get('title') or ''),
                artist=str(tr.get('artist') or ''),
                meta_line='16-bit 44.1 kHz FLAC' if res[1] in ('LOSSLESS', 'HI_RES_LOSSLESS') else f'TIDAL {res[1]}',
            )
            if self._np_active_mode and hasattr(self, 'np_drawer') and not self.np_drawer.isHidden():
                self._load_np_content(self._np_active_mode)
            elif self.stack.currentIndex() == TAB_NOW_PLAYING and hasattr(self, 'np_drawer'):
                mode = self._np_active_mode or 'lyrics'
                self._open_np_drawer(mode)

        self._run_bg(
            lambda: fetch_tidal_online_stream_url(tid, tok, cc, quality='LOSSLESS'),
            done_sim_play,
        )

    def _download_np_similar_tracks(self):
        urls = []
        for i in range(self.np_similar_list.count()):
            tr = self.np_similar_list.item(i).data(Qt.UserRole)
            if isinstance(tr, dict) and tr.get('url'):
                urls.append(str(tr['url']))
        if not urls:
            return
        self._pending_tidal_batch = {'key': urls[0], 'title': 'Semelhantes Poweramp', 'urls': urls}
        self._queued_display_names = {urls[0]: f'Semelhantes ({len(urls)} faixas)'}
        self.links.setPlainText(urls[0])
        self._switch(TAB_DOWNLOADS)
        self.add_jobs()

    def _open_library_selected_folder(self):
        folder_str = self.lib_folder_combo.currentData() if hasattr(self, 'lib_folder_combo') else str(self.base)
        p = Path(folder_str or str(self.base))
        if p.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))

    def showEvent(self, event):
        super().showEvent(event)
        if not getattr(self, '_lib_index_started', False):
            self._lib_index_started = True
            QTimer.singleShot(1500, self.refresh_library_index)
            QTimer.singleShot(900, self._restore_pending_downloads)
        if hasattr(self, '_media_filter') and QApplication.platformName() != 'offscreen':
            self._media_filter.register(int(self.winId()))

    # ---------- mini player, fila que sobrevive ao fechar e backup ----------
    def toggle_mini_player(self):
        if not hasattr(self, '_mini_player') or self._mini_player is None:
            self._mini_player = MiniPlayer(self)
            pos = str(self.settings.value('miniPlayerPos', '') or '')
            try:
                x, y = (int(v) for v in pos.split(','))
                self._mini_player.move(x, y)
            except ValueError:
                scr = QApplication.primaryScreen().availableGeometry()
                self._mini_player.move(scr.right() - 380, scr.bottom() - 120)
        if self._mini_player.isVisible():
            self._mini_player._restore()
        else:
            self._mini_player.show()
            self.showMinimized()

    def _pending_downloads_path(self) -> Path:
        return app_data() / 'pending_downloads.json'

    def _save_pending_downloads(self):
        """Guarda o que estava na fila/baixando para oferecer de novo na próxima abertura."""
        items = []
        for job in list(self.active_jobs.values()):
            if isinstance(job.get('url'), str) and job.get('url'):
                items.append({'svc': job.get('svc'), 'url': job['url'], 'disp': str(job.get('disp') or '')})
        for q in list(self.queue):
            if len(q) >= 2 and isinstance(q[1], str) and q[1]:
                items.append({'svc': q[0], 'url': q[1], 'disp': str(q[8]) if len(q) >= 9 else q[1]})
        path = self._pending_downloads_path()
        try:
            if items:
                path.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding='utf-8')
            elif path.exists():
                path.unlink()
        except OSError:
            pass

    def _restore_pending_downloads(self):
        path = self._pending_downloads_path()
        if not path.is_file():
            return
        try:
            items = json.loads(path.read_text(encoding='utf-8'))
            path.unlink()
        except (OSError, ValueError):
            return
        urls = []
        for it in items if isinstance(items, list) else []:
            u = str((it or {}).get('url') or '').strip()
            if u and u not in urls:
                urls.append(u)
        if not urls:
            return
        self.links.setPlainText('\n'.join(urls))
        self._log(f'↺ {len(urls)} download(s) não terminaram na última vez e voltaram para a caixa de links. '
                  'Clique em "Ir / Baixar" para continuar (o anti-duplicata pula o que já baixou).')
        self.bottom_title.setText(f'{len(urls)} download(s) pendente(s) da última sessão')

    _SECRET_HINTS = ('token', 'secret', 'password', 'senha', 'apikey', 'api_key', 'cookie', 'refresh')

    def export_settings(self):
        fn, _ = QFileDialog.getSaveFileName(self, 'Exportar configurações', str(Path.home() / 'ZeroMusic_config.json'), 'JSON (*.json)')
        if not fn:
            return
        data = {}
        for k in self.settings.allKeys():
            if any(h in k.lower() for h in self._SECRET_HINTS):
                continue
            v = self.settings.value(k)
            if isinstance(v, (str, int, float, bool)) or v is None:
                data[k] = v
            elif isinstance(v, (list, tuple)):
                data[k] = [str(x) for x in v]
            else:
                continue
        payload = {'app': 'Zero Music', 'format': 1, 'settings': data}
        try:
            Path(fn).write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding='utf-8')
            QMessageBox.information(self, APP, f'{len(data)} configurações exportadas para:\n{fn}')
        except OSError as e:
            QMessageBox.warning(self, APP, f'Não foi possível salvar: {e}')

    def import_settings(self):
        fn, _ = QFileDialog.getOpenFileName(self, 'Importar configurações', str(Path.home()), 'JSON (*.json)')
        if not fn:
            return
        try:
            payload = json.loads(Path(fn).read_text(encoding='utf-8'))
            data = payload.get('settings') if isinstance(payload, dict) else None
            if not isinstance(data, dict):
                raise ValueError('arquivo não é um backup do Zero Music')
        except (OSError, ValueError) as e:
            QMessageBox.warning(self, APP, f'Arquivo inválido: {e}')
            return
        n = 0
        for k, v in data.items():
            if any(h in str(k).lower() for h in self._SECRET_HINTS):
                continue
            self.settings.setValue(str(k), v)
            n += 1
        self.settings.sync()
        QMessageBox.information(self, APP, f'{n} configurações importadas. Feche e abra o Zero Music para aplicar tudo.')

    def closeEvent(self, event):
        if hasattr(self, '_mini_player') and self._mini_player is not None:
            self._mini_player.close()
        self._save_pending_downloads()
        if hasattr(self, '_media_filter'):
            self._media_filter.unregister()
        self.shutting_down = True
        log_perf('APP_CLOSING', active=len(self.active_jobs), queued=len(self.queue))
        self.pause_event.clear()
        self._finish_crossfade()
        self._audio_tick.stop()
        self._eq_req_id += 1
        self.player.stop()
        self.player.setSource(QUrl())
        if hasattr(self, '_thumb_pool'):
            self._thumb_pool.shutdown(wait=True, cancel_futures=True)
        for job in list(self.active_jobs.values()) + list(self._cancelling_jobs.values()):
            if job.get('cancel'):
                job['cancel'].set()
            w = job.get('worker')
            if w is not None:
                try:
                    w.abort_process_tree()
                    w.wait(4000)
                except RuntimeError:
                    pass
        for w in list(self._finishing_workers) + list(self.bg_workers) + list(getattr(self, '_workers', ())):
            if w is not None:
                try:
                    w.wait(4000)
                except RuntimeError:
                    pass
        self._drain_log_queue()
        log_perf('CLEAN_EXIT')
        super().closeEvent(event)


_CRASH_LOG_HANDLE = None


def _install_crash_logger():
    """Persist fatal Python/Qt/native stderr crashes and timestamps to crash.log in app_data()."""
    global _CRASH_LOG_HANDLE
    import faulthandler, traceback
    from PySide6.QtCore import QtMsgType, qInstallMessageHandler
    try:
        log_path = app_data() / 'crash.log'
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if log_path.is_file() and log_path.stat().st_size > 262144:
            bak = log_path.with_suffix('.log.bak')
            try:
                log_path.replace(bak)
            except OSError:
                pass
        fh = log_path.open('a', encoding='utf-8')
        _CRASH_LOG_HANDLE = fh
        fh.write(f'\n=== [{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}] Start MusicLibraryManager (frozen={getattr(sys, "frozen", False)}) ===\n')
        fh.flush()
        if getattr(sys, 'frozen', False):
            try:
                os.dup2(fh.fileno(), 2)
            except OSError:
                pass
        faulthandler.enable(file=fh, all_threads=True)

        prev_hook = sys.excepthook

        def hook(exc_type, exc_val, exc_tb):
            fh.write(f'[{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}] Unhandled exception:\n')
            traceback.print_exception(exc_type, exc_val, exc_tb, file=fh)
            fh.flush()
            if prev_hook:
                prev_hook(exc_type, exc_val, exc_tb)

        sys.excepthook = hook

        def thread_hook(args):
            fh.write(f'[{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}] Thread exception in {getattr(args.thread, "name", "?")}: \n')
            traceback.print_exception(args.exc_type, args.exc_value, args.exc_traceback, file=fh)
            fh.flush()

        threading.excepthook = thread_hook

        def qt_msg_handler(mode, ctx, message):
            if mode in (QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg):
                fh.write(f'[{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}] QT {mode}: {message}\n')
                fh.flush()

        qInstallMessageHandler(qt_msg_handler)
    except Exception:
        pass


def _run_frozen_tidal_verification(qa: QApplication, win: MainWindow) -> int:
    """Exercise PlaylistPreviewDialog, concurrent TIDAL batch, and Spotify->TIDAL v2 matching inside EXE."""
    import tempfile
    from PySide6.QtWidgets import QDialog
    url = 'https://tidal.com/playlist/db009366-48f6-42f6-a42d-99b16c862568'
    tmp_dir = Path(tempfile.mkdtemp(prefix='mlm_verify_frozen_'))
    try:
        tinfo = read_tidal_token_info()
        if not tinfo.get('connected'):
            print('VERIFY_ERROR: no TIDAL token configured on host')
            return 3
        win.showMinimized()
        dlg = PlaylistPreviewDialog(win, url)
        def poll_dlg():
            if dlg.dl_sel_btn.isEnabled() and not dlg._workers:
                dlg._confirm()
            elif dlg.isVisible():
                QTimer.singleShot(100, poll_dlg)
        QTimer.singleShot(100, poll_dlg)
        res_dlg = dlg.exec()
        for w in list(getattr(dlg, '_workers', ())):
            w.wait(2000)
        tracks = list(getattr(dlg, 'tracks', []) or [])
        sel_urls = list(getattr(dlg, 'selected_urls', []) or [])
        p_title = getattr(dlg, 'preview_title', 'Tudao') or 'Tudao'
        dlg.deleteLater()
        if res_dlg != QDialog.Accepted or not sel_urls:
            print('VERIFY_ERROR: preview dialog did not load/accept tracks')
            return 2

        track_urls = sel_urls[:16]
        win.path_box.setText(str(tmp_dir))
        win.download_policy.setCurrentIndex(max(0, win.download_policy.findData('auto')))
        win.quality.setCurrentIndex(max(0, win.quality.findData('max')))
        win.concurrent_combo.setCurrentIndex(max(0, win.concurrent_combo.findData(4)))
        win._pending_tidal_batch = {'key': track_urls[0], 'title': p_title, 'urls': track_urls, 'tracks': tracks[:16]}
        win._queued_display_names = {track_urls[0]: f'{p_title} ({len(track_urls)} faixas)'}
        win.links.setPlainText(track_urls[0])
        win.add_jobs()
        deadline = time.monotonic() + 50.0
        while time.monotonic() < deadline:
            qa.processEvents()
            win._drain_log_queue()
            if not win.active_jobs and not win.queue:
                break
            time.sleep(0.05)

        flacs = list(tmp_dir.rglob('*.flac'))
        sp_prev = fetch_playlist_preview('https://open.spotify.com/playlist/6lUszg6R0pKgphRnQDKkUB')
        sp_sample = (sp_prev.get('tracks') or [])[:12]
        _, sp_matched = match_tracks_to_tidal_flac(sp_sample, tinfo.get('token', ''), tinfo.get('country_code', 'BR'))
        print(f'VERIFY_FROZEN_TIDAL tracks_preview={len(tracks)} batch={len(track_urls)} downloaded_flac={len(flacs)} spotify_matched={sp_matched}/{len(sp_sample)}')
        return 0 if (flacs and sp_matched >= 10) else 4
    finally:
        try:
            win.close()
            qa.processEvents()
        except Exception:
            pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main():
    preload_engine_modules()
    if '--build-check' in sys.argv:
        from concurrent.futures import ThreadPoolExecutor
        from tidal_engine import _make_tidal_api
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: _make_tidal_api('test', '1', 'BR').session.close(), range(4)))
        print(f'Music Library Manager - Qt {QApplication.applicationVersion() or "6.12.0"} - importacoes OK')
        return
    _install_crash_logger()
    log_perf('APP_START', frozen=getattr(sys, 'frozen', False), pid=os.getpid())
    qa = QApplication(sys.argv)
    qa.setApplicationName(APP)
    qa.setStyle('Fusion')
    qa.setStyleSheet(QSS)
    # Pace continuous animations to the monitor's refresh rate (up to 180 Hz) and
    # load the reduced-motion preference before any window is built.
    _app_settings = QSettings('LocalDesktop', APP_ID)
    ui_motion.detect_from_app(qa, _app_settings)

    def _reapply_refresh_hz(*_a):
        ui_motion.detect_from_app(qa, _app_settings)
    try:
        scr0 = qa.primaryScreen()
        if scr0 is not None:
            scr0.refreshRateChanged.connect(_reapply_refresh_hz)
        qa.primaryScreenChanged.connect(_reapply_refresh_hz)
    except Exception:
        pass
    log_perf('REFRESH_HZ', hz=f'{ui_motion.refresh_hz():.0f}', frame_ms=ui_motion.frame_interval_ms())
    win = MainWindow()
    if '--verify-frozen-tidal' in sys.argv:
        rc = _run_frozen_tidal_verification(qa, win)
        sys.exit(rc)
    win.show()
    sys.exit(qa.exec())


if __name__ == '__main__':
    main()
