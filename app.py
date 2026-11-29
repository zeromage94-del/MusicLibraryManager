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
import threading
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

from PySide6.QtCore import QAbstractNativeEventFilter, QProcess, QProcessEnvironment, QSettings, Qt, QTimer, QUrl, QThread, Signal
from PySide6.QtGui import QDesktopServices, QImage, QKeySequence, QPixmap, QShortcut
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QFrame,
    QGridLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QRadioButton,
    QSlider, QStackedWidget, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget, QHeaderView, QScrollArea, QAbstractItemView,
)

from audio_engine import (
    DownloadCache,
    apply_replaygain,
    copy_files_to_mtp,
    copy_folder_to_device,
    export_compact_copy,
    extract_embedded_cover_bytes,
    extract_lyrics_to_lrc,
    fetch_playlist_preview,
    fetch_similar_tracks_for_seeds,
    fetch_tidal_user_playlists,
    list_mtp_subfolders,
    list_mtp_targets,
    log_perf,
    match_tracks_to_tidal_flac,
    parse_progress_line,
    search_tidal_v2_tracks,
    spectral_lossless_check,
    write_poweramp_m3u8,
)
from playlist_api import can_submit_url
from tidal_engine import (
    download_tidal_resource_native,
    download_ytdlp_native,
    fetch_tidal_online_stream_url,
    preload_engine_modules,
)

APP = 'Music Library Manager'
APP_ID = 'MusicLibraryManager'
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
    if exp > 0 and ref and (exp - now_ts) < 86400:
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
    if htok and href and hexp > 0 and (hexp - now_ts) < 86400:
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
        shutil.move(str(src), str(dest))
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


QSS = '''
QWidget { background: #09090b; color: #f4f4f5; font-family: "Segoe UI"; font-size: 12px; }
QMainWindow, QWidget#shell { background: #000000; }
QFrame#topbar, QFrame#bottombar { background: #050507; border-top: 1px solid #18181d; }
QFrame#sidebar, QFrame#mainstage, QFrame#rightpanel { background: #0b0b0e; border: 1px solid #1b1b22; border-radius: 10px; }
QFrame#card { background: #141418; border: 1px solid #22222a; border-radius: 10px; }
QFrame#hero { background: qlineargradient(x1:0,y1:0,x2:1,y2:1, stop:0 #0b242a, stop:0.55 #0e333c, stop:1 #09131a); border: 1px solid #155260; border-radius: 12px; }
QFrame#hero QLabel, QFrame#hero QLineEdit { background: transparent; }
QFrame#hero QLineEdit { background: rgba(0, 0, 0, 0.45); border: 1px solid rgba(255,255,255,0.2); border-radius: 18px; padding: 9px 14px; color: #ffffff; }
QLabel { background: transparent; }
QLabel#headline { font-size: 21px; font-weight: 800; color: #ffffff; }
QLabel#sub { font-size: 12px; color: #9ea0aa; }
QLabel#pill { background: #102a30; border: 1px solid #195561; border-radius: 14px; padding: 5px 11px; color: #00e5ff; font-weight: 700; }
QLabel#pillwarn { background: #261e12; border: 1px solid #6b4f1d; border-radius: 14px; padding: 5px 11px; color: #f6c96e; font-weight: 600; }
QPushButton { border-radius: 16px; border: 1px solid #2a2a33; background: #1b1b21; color: #f4f4f5; padding: 8px 14px; font-weight: 600; }
QPushButton:hover { background: #26262f; border-color: #3f3f4d; }
QPushButton:pressed { background: #31313c; }
QPushButton:disabled { color: #61616b; background: #141418; }
QPushButton#primary { background: #00e5ff; border: 1px solid #00e5ff; color: #000000; font-weight: 800; }
QPushButton#primary:hover { background: #52efff; border-color: #52efff; }
QPushButton#chip { border-radius: 14px; border: 1px solid #262630; background: #17171d; color: #e4e4e7; padding: 6px 12px; font-size: 12px; font-weight: 600; }
QPushButton#chip:hover { background: #24242d; border-color: #3a3a48; }
QPushButton#chip:checked { background: #ffffff; color: #000000; border-color: #ffffff; }
QPushButton#side { text-align: left; border: none; border-radius: 8px; background: transparent; padding: 10px 12px; color: #a1a1aa; font-weight: 600; }
QPushButton#side:hover { background: #18181e; color: #ffffff; }
QPushButton#side:checked { background: #1f1f27; color: #00e5ff; font-weight: 700; }
QPushButton#navcircle { border-radius: 16px; border: none; background: #16161c; color: #ffffff; min-width: 32px; max-width: 32px; min-height: 32px; max-height: 32px; padding: 0; font-size: 14px; font-weight: 700; }
QPushButton#navcircle:hover { background: #25252e; }
QPushButton#navcircle:disabled { color: #52525b; background: #0e0e12; }
QLineEdit#omnibar { background: #16161c; border: 1px solid #282832; border-radius: 19px; padding: 9px 16px; color: #ffffff; font-size: 13px; }
QLineEdit#omnibar:focus { border: 1px solid #00e5ff; background: #1d1d25; }
QLabel#statvalue { color: #00e5ff; font-size: 20px; font-weight: 800; }
QLabel#statlabel { color: #9ea0aa; font-size: 11px; }
QScrollArea { border:none; background:transparent; }
QListWidget { background: transparent; border: none; outline: none; }
QListWidget::item { border-radius: 8px; padding: 7px 8px; color: #d4d4d8; }
QListWidget::item:hover { background: #18181f; }
QListWidget::item:selected { background: #122f36; color: #00e5ff; font-weight: 700; }
QTableWidget::item:selected { background: #12333b; color: #00e5ff; }
QComboBox QAbstractItemView { background: #1b1b22; selection-background-color: #00e5ff; selection-color: #000000; }
QLineEdit, QPlainTextEdit, QComboBox { background: #141418; border: 1px solid #2a2a33; border-radius: 8px; padding: 8px 10px; selection-background-color: #00e5ff; selection-color: #000000; color: #ffffff; }
QPlainTextEdit { font-family: 'Consolas'; font-size: 11px; }
QTableWidget { background: #0d0d10; alternate-background-color: #131318; border: 1px solid #202028; border-radius: 8px; gridline-color: #1b1b22; }
QHeaderView::section { background: #141419; padding: 8px; border: none; border-bottom: 1px solid #24242d; font-weight: 700; color: #9ea0aa; }
QProgressBar { background: #22222b; border: 0; border-radius: 4px; height: 6px; }
QProgressBar::chunk { background: #00e5ff; border-radius: 4px; }
QCheckBox { spacing: 9px; background: transparent; }
'''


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
        self.browser_btn = QPushButton('⚡ Conectar TIDAL 1-Clique (FLAC 16-bit + Hi-Res Híbrido)')
        self.browser_btn.setObjectName('primary')
        self.browser_btn.clicked.connect(self._start_browser_auth)
        row1.addWidget(self.browser_btn)
        self.cancel_poll_btn = QPushButton('Cancelar espera')
        self.cancel_poll_btn.clicked.connect(self._stop_polling)
        row1.addWidget(self.cancel_poll_btn)
        ol.addLayout(row1)
        self.device_lbl = QLabel('')
        self.device_lbl.setObjectName('sub')
        self.device_lbl.setWordWrap(True)
        ol.addWidget(self.device_lbl)

        pkce_row = QHBoxLayout()
        self.pkce_btn = QPushButton('💎 Login Completo PKCE (16-bit + 24-bit Hi-Res em 1 Token)')
        self.pkce_btn.clicked.connect(self._start_pkce_auth)
        pkce_row.addWidget(self.pkce_btn)
        self.pkce_url_input = QLineEdit()
        self.pkce_url_input.setPlaceholderText('Cole aqui a URL final https://tidal.com/android/login/auth?code=...')
        self.pkce_url_input.setVisible(False)
        pkce_row.addWidget(self.pkce_url_input, stretch=1)
        self.pkce_confirm_btn = QPushButton('Confirmar PKCE')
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
        paste_btn = QPushButton('Colar')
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
        self.save_btn = QPushButton('Validar e Salvar Token')
        self.save_btn.setObjectName('primary')
        self.save_btn.clicked.connect(self._validate_and_save)
        act_row.addWidget(self.save_btn)
        import_btn = QPushButton('Importar JSON...')
        import_btn.clicked.connect(self._import_json)
        act_row.addWidget(import_btn)
        clear_btn = QPushButton('Desconectar')
        clear_btn.clicked.connect(self._clear_token)
        act_row.addWidget(clear_btn)
        ml.addLayout(act_row)
        layout.addWidget(manual_card)

        close_row = QHBoxLayout()
        close_row.addStretch()
        close_btn = QPushButton('Fechar')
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
        self.select_all_chk = QCheckBox('Selecionar todas')
        self.select_all_chk.setChecked(True)
        self.select_all_chk.toggled.connect(self._set_all_checked)
        bar.addWidget(self.select_all_chk)
        self.filter_input = QLineEdit()
        self.filter_input.setPlaceholderText('Filtrar por título ou artista...')
        self.filter_input.textChanged.connect(self._apply_filter)
        bar.addWidget(self.filter_input, stretch=1)
        self.match_tidal_btn = QPushButton('💎 Converter → TIDAL FLAC (ISRC)')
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
        b_cancel = QPushButton('Cancelar')
        b_cancel.clicked.connect(self.reject)
        self.dl_sel_btn = QPushButton('⬇ Baixar Selecionadas')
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
        hdr.setStyleSheet('font-size:15px; font-weight:800; color:#00e5ff;')
        hdr.setWordWrap(True)
        layout.addWidget(hdr)

        sub = QLabel('Curadoria baseada no catálogo TIDAL para expandir sua playlist offline / Poweramp:')
        sub.setObjectName('sub')
        layout.addWidget(sub)

        bar = QHBoxLayout()
        chk_all = QCheckBox('Selecionar todas')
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
        b_skip = QPushButton('Pular sugestões')
        b_skip.clicked.connect(self.reject)
        b_add = QPushButton('✨ Adicionar Selecionadas ao Download')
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

        self.rb_mtp = QRadioButton('📱 Celular Android / Dispositivo USB (MTP — ex.: S25+ de Felipe)')
        self.rb_mtp.setChecked(True)
        layout.addWidget(self.rb_mtp)

        mtp_box = QFrame()
        mtp_box.setObjectName('card')
        ml = QGridLayout(mtp_box)
        ml.setContentsMargins(10, 10, 10, 10)
        ml.setSpacing(8)
        ml.addWidget(QLabel('Dispositivo / Armazenamento:'), 0, 0)
        self.dev_combo = QComboBox()
        self.dev_combo.currentIndexChanged.connect(self._on_device_changed)
        ml.addWidget(self.dev_combo, 0, 1)
        ref_btn = QPushButton('🔄 Atualizar')
        ref_btn.clicked.connect(self._reload_devices)
        ml.addWidget(ref_btn, 0, 2)

        ml.addWidget(QLabel('Pasta no Celular:'), 1, 0)
        self.sub_combo = QComboBox()
        ml.addWidget(self.sub_combo, 1, 1, 1, 2)

        ml.addWidget(QLabel('Subpasta da playlist (opcional):'), 2, 0)
        self.sub_name_input = QLineEdit(self.src_dir.name if self.src_dir.name.startswith('DOWNLOAD FEITO') else 'MusicLibraryManager')
        self.sub_name_input.setPlaceholderText('Ex.: Tudao (deixe vazio para copiar direto em Music)')
        ml.addWidget(self.sub_name_input, 2, 1, 1, 2)
        layout.addWidget(mtp_box)

        self.rb_fs = QRadioButton('📁 Pasta normal no PC / Pendrive / Cartão SD (com letra C:\\, D:\\, E:\\)')
        layout.addWidget(self.rb_fs)
        fs_row = QHBoxLayout()
        self.fs_input = QLineEdit(str(self.host.settings.value('lastDeviceDir', str(Path.home()))))
        fs_row.addWidget(self.fs_input, stretch=1)
        fs_btn = QPushButton('Escolher Pasta...')
        fs_btn.clicked.connect(self._pick_fs)
        fs_row.addWidget(fs_btn)
        layout.addLayout(fs_row)

        fmt_row = QHBoxLayout()
        fmt_row.addWidget(QLabel('Formato de envio:'))
        self.fmt_combo = QComboBox()
        self.fmt_combo.addItem('Manter originais (FLAC Hi-Res / M4A • ideal Poweramp)', 'orig')
        self.fmt_combo.addItem('⌚ Converter p/ Relógio (MP3 256 kbps • Huawei Fit 5 / Universal)', 'mp3_watch')
        self.fmt_combo.addItem('📱 Compactar p/ Celular (Opus 160 kbps • menor espaço)', 'opus')
        fmt_row.addWidget(self.fmt_combo, stretch=1)
        layout.addLayout(fmt_row)

        self.m3u_chk = QCheckBox('🎧 Criar playlist .m3u8 (pronta para importar no Poweramp)')
        self.m3u_chk.setChecked(True)
        layout.addWidget(self.m3u_chk)

        foot = QHBoxLayout()
        foot.addStretch()
        b_cancel = QPushButton('Cancelar')
        b_cancel.clicked.connect(self.reject)
        b_send = QPushButton('📲 Enviar Agora')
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

        def run_ytdlp(target_url: str, with_progress: bool = False):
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
                                tracks, c['tidal_token'], c.get('tidal_cc', 'BR')
                            )
                            log_perf('MATCH_DONE', matched=matched_cnt, total=len(matched_tracks), ms=int((time.perf_counter() - t_match0) * 1000))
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
                                        sub_yt = run_ytdlp(q_target)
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

                if use_subprocess and not cancel_ev.is_set() and c.get('program'):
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

        # Post-processing completely off UI thread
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

        audits = []
        for f in recent:
            if c.get('do_rg'):
                apply_replaygain(f, ffmpeg_bin=ffmpeg_bin)
            if c.get('do_lrc'):
                extract_lyrics_to_lrc(f)
        for f in recent[:12]:
            try:
                audits.append(flac_audit(f))
            except Exception:
                pass
        if recent and c.get('tidal_quality') == 'mp3_watch' and svc == 'TIDAL' and ffmpeg_bin:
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
        if recent and c.get('do_compact') and ffmpeg_bin:
            comp_dir = target_dir / 'Compacto Opus (Celular)'
            comp = export_compact_copy(recent, comp_dir, codec='opus', bitrate='160k', ffmpeg_bin=ffmpeg_bin)
            if comp:
                emit_log(f'  ✓ {len(comp)} cópia(s) compacta(s) Opus 160k em: {comp_dir}')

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


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('Music Library Manager v0.7 — TIDAL FLAC & Spotify Downloader')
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
        self._finishing_workers: set[QThread] = set()
        self.pause_event = threading.Event()
        self.bg_workers: set[BgWorker] = set()
        self._log_queue: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._progress_queue: queue.SimpleQueue[tuple[int, dict]] = queue.SimpleQueue()
        self._done_queue: queue.SimpleQueue[tuple[int, dict]] = queue.SimpleQueue()
        self.download_cache = DownloadCache(app_data() / 'download_cache.json')
        self.last_download_dir: Path | None = None
        self.nav_history: list[int] = [TAB_DOWNLOADS]
        self.nav_pos: int = 0
        self.shutting_down = False
        self.scan_rows: list[tuple[str, str, str, str, str, str, str]] = []

        # Integrated audio player
        self.audio_output = QAudioOutput(self)
        self.audio_output.setVolume(0.85)
        self.player = QMediaPlayer(self)
        self.player.setAudioOutput(self.audio_output)

        self._build()
        if hasattr(self, 'log'):
            self.log.setMaximumBlockCount(1500)
        self._log_timer = QTimer(self)
        self._log_timer.setInterval(80)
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
        outer.setSpacing(8)

        # Top global bar
        topbar = QFrame()
        topbar.setObjectName('topbar')
        topbar.setFixedHeight(50)
        tb = QHBoxLayout(topbar)
        tb.setContentsMargins(6, 2, 6, 2)
        tb.setSpacing(8)

        self.nav_back_btn = QPushButton('‹')
        self.nav_back_btn.setObjectName('navcircle')
        self.nav_back_btn.clicked.connect(self._nav_back)
        tb.addWidget(self.nav_back_btn)

        self.nav_fwd_btn = QPushButton('›')
        self.nav_fwd_btn.setObjectName('navcircle')
        self.nav_fwd_btn.clicked.connect(self._nav_forward)
        tb.addWidget(self.nav_fwd_btn)

        home_btn = QPushButton('⌂')
        home_btn.setObjectName('navcircle')
        home_btn.clicked.connect(lambda: self._switch(TAB_DOWNLOADS))
        tb.addWidget(home_btn)

        self.omni_input = QLineEdit()
        self.omni_input.setObjectName('omnibar')
        self.omni_input.setPlaceholderText('Cole link TIDAL (FLAC), Spotify, YouTube Music, Bandcamp ou SoundCloud...')
        self.omni_input.returnPressed.connect(self.download_from_omnibar)
        tb.addWidget(self.omni_input, stretch=1)

        omni_dl = QPushButton('⬇ Baixar')
        omni_dl.setObjectName('primary')
        omni_dl.clicked.connect(self.download_from_omnibar)
        tb.addWidget(omni_dl)

        quick_folder_btn = QPushButton('📁 Pasta')
        quick_folder_btn.setToolTip('Escolher pasta onde os downloads serão salvos')
        quick_folder_btn.clicked.connect(self.pick_download_folder)
        tb.addWidget(quick_folder_btn)

        self.top_tidal_btn = QPushButton('🔑 Token TIDAL')
        self.top_tidal_btn.setObjectName('chip')
        self.top_tidal_btn.clicked.connect(self.tidal_login)
        tb.addWidget(self.top_tidal_btn)

        cfg_btn = QPushButton('⚙')
        cfg_btn.setObjectName('navcircle')
        cfg_btn.setToolTip('Configurações')
        cfg_btn.clicked.connect(lambda: self._switch(TAB_SETTINGS))
        tb.addWidget(cfg_btn)
        outer.addWidget(topbar)

        # 3-Column body
        body = QHBoxLayout()
        body.setSpacing(8)

        # Left sidebar
        aside = QFrame()
        aside.setObjectName('sidebar')
        aside.setFixedWidth(226)
        side = QVBoxLayout(aside)
        side.setContentsMargins(10, 12, 10, 12)
        side.setSpacing(6)

        lib_head = QHBoxLayout()
        title = QLabel('♦ TIDAL Hi-Fi')
        title.setStyleSheet('font-size:15px; font-weight:900; color:#00e5ff; letter-spacing:0.4px;')
        lib_head.addWidget(title)
        lib_head.addStretch()
        tok_small = QPushButton('+ Token')
        tok_small.setObjectName('chip')
        tok_small.clicked.connect(self.tidal_login)
        lib_head.addWidget(tok_small)
        side.addLayout(lib_head)

        self.nav_buttons: list[QPushButton] = []
        self.nav_indices: list[int] = []
        nav_items = [
            ('⬇  Baixar Músicas', TAB_DOWNLOADS),
            ('🌐  Explorar TIDAL', TAB_EXPLORE),
            ('♫  Músicas Baixadas', TAB_LIBRARY),
            ('🕒  Histórico', TAB_HISTORY),
            ('⚙  Configurações', TAB_SETTINGS),
        ]
        for label, tab_idx in nav_items:
            b = QPushButton(label)
            b.setObjectName('side')
            b.setCheckable(True)
            b.clicked.connect(lambda _=False, idx=tab_idx: self._switch(idx))
            side.addWidget(b)
            self.nav_buttons.append(b)
            self.nav_indices.append(tab_idx)

        pl_hdr = QLabel('TODAS AS PLAYLISTS')
        pl_hdr.setStyleSheet('font-size:10px; font-weight:800; color:#71717a; margin-top:8px; padding-left:4px;')
        side.addWidget(pl_hdr)
        self.sidebar_playlists_list = QListWidget()
        self.sidebar_playlists_list.setMaximumHeight(160)
        self.sidebar_playlists_list.itemClicked.connect(self._on_sidebar_playlist_clicked)
        side.addWidget(self.sidebar_playlists_list)

        side.addStretch()
        tip = QFrame()
        tip.setObjectName('card')
        tl = QVBoxLayout(tip)
        tl.setContentsMargins(10, 10, 10, 10)
        tl.setSpacing(5)
        tl.addWidget(QLabel('<b>TIDAL + Offline Poweramp</b>'))
        t_flac = QLabel('FLAC até 24-bit/192 kHz • MP3 256k p/ Huawei Fit 5 • Envio MTP S25+.')
        t_flac.setObjectName('sub')
        t_flac.setWordWrap(True)
        tl.addWidget(t_flac)
        side.addWidget(tip)
        body.addWidget(aside)

        # Center main stage
        main_panel = QFrame()
        main_panel.setObjectName('mainstage')
        main_l = QVBoxLayout(main_panel)
        main_l.setContentsMargins(14, 14, 14, 14)
        self.stack = QStackedWidget()
        main_l.addWidget(self.stack)
        body.addWidget(main_panel, stretch=1)

        # Right panel (Token + Batch Summary + Quick Access)
        right_panel = QFrame()
        right_panel.setObjectName('rightpanel')
        right_panel.setFixedWidth(258)
        rp = QVBoxLayout(right_panel)
        rp.setContentsMargins(12, 12, 12, 12)
        rp.setSpacing(10)

        rp_hdr = QLabel('Atividade & Token')
        rp_hdr.setStyleSheet('font-size:13px; font-weight:800;')
        rp.addWidget(rp_hdr)

        self.art_box = QFrame()
        self.art_box.setFixedHeight(164)
        self.art_box.setStyleSheet('background: qlineargradient(x1:0,y1:0,x2:1,y2:1, stop:0 #0b242a, stop:1 #11131a); border-radius:10px; border:1px solid #1c3a44;')
        al = QVBoxLayout(self.art_box)
        al.setContentsMargins(4, 4, 4, 4)
        al.setAlignment(Qt.AlignCenter)
        self.art_cover_lbl = QLabel('♦')
        self.art_cover_lbl.setStyleSheet('font-size:40px; color:#00e5ff;')
        self.art_cover_lbl.setAlignment(Qt.AlignCenter)
        al.addWidget(self.art_cover_lbl)
        rp.addWidget(self.art_box)

        self.right_track_title = QLabel('Pronto para baixar')
        self.right_track_title.setStyleSheet('font-size:14px; font-weight:800;')
        self.right_track_title.setWordWrap(True)
        rp.addWidget(self.right_track_title)

        self.right_track_meta = QLabel('Cole o link da playlist ou música e clique em Baixar.')
        self.right_track_meta.setObjectName('sub')
        self.right_track_meta.setWordWrap(True)
        rp.addWidget(self.right_track_meta)

        self.right_open_last_btn = QPushButton('📂 Abrir Último Download')
        self.right_open_last_btn.clicked.connect(self.open_last_download_folder)
        rp.addWidget(self.right_open_last_btn)

        tok_card = QFrame()
        tok_card.setObjectName('card')
        tc = QVBoxLayout(tok_card)
        tc.setContentsMargins(10, 10, 10, 10)
        tc.setSpacing(6)
        tc.addWidget(QLabel('<b>TOKEN TIDAL (FLAC)</b>'))
        self.right_tidal_detail = QLabel('Verificando sessão TIDAL...')
        self.right_tidal_detail.setObjectName('sub')
        self.right_tidal_detail.setWordWrap(True)
        tc.addWidget(self.right_tidal_detail)
        tok_btn = QPushButton('Configurar Token TIDAL')
        tok_btn.setObjectName('primary')
        tok_btn.clicked.connect(self.tidal_login)
        tc.addWidget(tok_btn)
        rp.addWidget(tok_card)

        q_card = QFrame()
        q_card.setObjectName('card')
        qc = QVBoxLayout(q_card)
        qc.setContentsMargins(10, 10, 10, 10)
        qc.setSpacing(6)
        qc.addWidget(QLabel('<b>RESUMO DA FILA</b>'))
        self.right_queue_summary = QLabel('Fila vazia • 8 conexões')
        self.right_queue_summary.setObjectName('sub')
        self.right_queue_summary.setWordWrap(True)
        qc.addWidget(self.right_queue_summary)
        row_q = QHBoxLayout()
        b_hist = QPushButton('Histórico')
        b_hist.setObjectName('chip')
        b_hist.clicked.connect(lambda: self._switch(TAB_HISTORY))
        b_lib = QPushButton('Músicas')
        b_lib.setObjectName('chip')
        b_lib.clicked.connect(lambda: self._switch(TAB_LIBRARY))
        row_q.addWidget(b_hist)
        row_q.addWidget(b_lib)
        qc.addLayout(row_q)
        rp.addWidget(q_card)
        rp.addStretch()
        body.addWidget(right_panel)

        outer.addLayout(body, stretch=1)

        # Bottom TIDAL-inspired player + queue bar
        bottombar = QFrame()
        bottombar.setObjectName('bottombar')
        bottombar.setFixedHeight(64)
        bb = QHBoxLayout(bottombar)
        bb.setContentsMargins(12, 4, 12, 4)
        bb.setSpacing(12)

        self.bottom_art_thumb = QLabel('♦')
        self.bottom_art_thumb.setFixedSize(44, 44)
        self.bottom_art_thumb.setAlignment(Qt.AlignCenter)
        self.bottom_art_thumb.setStyleSheet('background:#141418; border:1px solid #24242d; border-radius:6px; color:#00e5ff; font-size:18px;')
        bb.addWidget(self.bottom_art_thumb)

        bl = QVBoxLayout()
        bl.setSpacing(1)
        self.bottom_title = QLabel('Pronto para baixar')
        self.bottom_title.setStyleSheet('font-weight:700;')
        self.bottom_sub = QLabel(f'Pasta: {self.base}')
        self.bottom_sub.setObjectName('sub')
        bl.addWidget(self.bottom_title)
        bl.addWidget(self.bottom_sub)
        bb.addLayout(bl, stretch=1)

        bc = QVBoxLayout()
        bc.setSpacing(4)
        bc_btns = QHBoxLayout()
        bc_btns.setAlignment(Qt.AlignCenter)
        b_prev = QPushButton('⏮')
        b_prev.setObjectName('navcircle')
        b_prev.setToolTip('Faixa anterior (tecla Mídia Anterior)')
        b_prev.clicked.connect(self._play_prev_track)
        self.bottom_play_btn = QPushButton('▶')
        self.bottom_play_btn.setObjectName('navcircle')
        self.bottom_play_btn.setToolTip('Tocar / Pausar (tecla Play/Pause do teclado)')
        self.bottom_play_btn.clicked.connect(self._toggle_play_pause)
        b_next = QPushButton('⏭')
        b_next.setObjectName('navcircle')
        b_next.setToolTip('Próxima faixa (tecla Próxima Mídia)')
        b_next.clicked.connect(self._play_next_track)
        self.bottom_speed_pill = QLabel(f'{DEFAULT_THREADS} conexões')
        self.bottom_speed_pill.setObjectName('sub')
        self.bottom_pause_btn = QPushButton('⏸ Pausar')
        self.bottom_pause_btn.setObjectName('chip')
        self.bottom_pause_btn.clicked.connect(self.toggle_pause_queue)
        b_cancel = QPushButton('✖ Cancelar')
        b_cancel.setObjectName('chip')
        b_cancel.clicked.connect(self.cancel)
        b_open = QPushButton('Abrir Pasta')
        b_open.setObjectName('chip')
        b_open.clicked.connect(self.open_folder)
        bc_btns.addWidget(b_prev)
        bc_btns.addWidget(self.bottom_play_btn)
        bc_btns.addWidget(b_next)
        bc_btns.addSpacing(8)
        bc_btns.addWidget(self.bottom_speed_pill)
        bc_btns.addWidget(self.bottom_pause_btn)
        bc_btns.addWidget(b_cancel)
        bc_btns.addWidget(b_open)
        bc.addLayout(bc_btns)
        self.bottom_progress = QProgressBar()
        self.bottom_progress.setRange(0, 100)
        self.bottom_progress.setValue(0)
        self.bottom_progress.setFixedWidth(260)
        bc.addWidget(self.bottom_progress, alignment=Qt.AlignCenter)
        bb.addLayout(bc)

        br = QHBoxLayout()
        br.setSpacing(6)
        vol_lbl = QLabel('🔊')
        vol_lbl.setObjectName('sub')
        self.bottom_vol_slider = QSlider(Qt.Horizontal)
        self.bottom_vol_slider.setRange(0, 100)
        self.bottom_vol_slider.setValue(85)
        self.bottom_vol_slider.setFixedWidth(74)
        self.bottom_vol_slider.valueChanged.connect(lambda v: self.audio_output.setVolume(v / 100.0))
        self.bottom_quality_pill = QLabel('Hi-Fi Ready')
        self.bottom_quality_pill.setObjectName('pill')
        br.addWidget(vol_lbl)
        br.addWidget(self.bottom_vol_slider)
        br.addWidget(self.bottom_quality_pill)
        bb.addLayout(br)
        outer.addWidget(bottombar)

        self.setCentralWidget(shell)

        self._make_downloads()  # 0 TAB_DOWNLOADS
        self._make_history()    # 1 TAB_HISTORY
        self._make_library()    # 2 TAB_LIBRARY
        self._make_settings()   # 3 TAB_SETTINGS
        self._make_explore()    # 4 TAB_EXPLORE
        self._apply_responsive_wraps()
        self._switch(TAB_DOWNLOADS, record=False)

        self._media_filter = _WindowsMediaKeyFilter(self)
        qa_inst = QApplication.instance()
        if qa_inst is not None:
            qa_inst.installNativeEventFilter(self._media_filter)
        QShortcut(QKeySequence(Qt.Key_MediaPlay), self, activated=self._toggle_play_pause)
        QShortcut(QKeySequence(Qt.Key_MediaTogglePlayPause), self, activated=self._toggle_play_pause)
        QShortcut(QKeySequence(Qt.Key_MediaNext), self, activated=self._play_next_track)
        QShortcut(QKeySequence(Qt.Key_MediaPrevious), self, activated=self._play_prev_track)

    def _apply_responsive_wraps(self):
        for lbl in self.stack.findChildren(QLabel):
            if lbl.objectName() in ('pill', 'pillwarn'):
                continue
            lbl.setMinimumWidth(0)
            par = lbl.parentWidget()
            par_ly = par.layout() if par else None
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

    def _switch(self, idx: int, record: bool = True):
        if idx < 0 or idx >= self.stack.count():
            return
        self.stack.setCurrentIndex(idx)
        for btn, tab_idx in zip(self.nav_buttons, self.nav_indices):
            btn.setChecked(tab_idx == idx)
        if record and (not self.nav_history or self.nav_history[self.nav_pos] != idx):
            self.nav_history = self.nav_history[: self.nav_pos + 1]
            self.nav_history.append(idx)
            self.nav_pos = len(self.nav_history) - 1
        self._update_nav_buttons()
        if idx == TAB_HISTORY:
            self.refresh_history()
        elif idx == TAB_LIBRARY:
            self._refresh_library_folder_combo()
            self.scan_library()

    def _update_nav_buttons(self):
        self.nav_back_btn.setEnabled(self.nav_pos > 0)
        self.nav_fwd_btn.setEnabled(self.nav_pos < len(self.nav_history) - 1)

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
        pick_btn = QPushButton('Escolher Pasta...')
        pick_btn.clicked.connect(self.pick_download_folder)
        folder_row.addWidget(pick_btn)
        open_btn = QPushButton('Abrir Pasta')
        open_btn.clicked.connect(self.open_folder)
        folder_row.addWidget(open_btn)
        self.open_last_btn = QPushButton('Último DOWNLOAD FEITO')
        self.open_last_btn.setEnabled(False)
        self.open_last_btn.clicked.connect(self.open_last_download_folder)
        folder_row.addWidget(self.open_last_btn)
        logs_btn = QPushButton('📋 Abrir Logs')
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
        self.quality = QComboBox()
        self.quality.addItem('FLAC Máxima Hi-Res: até 24-bit / 192 kHz (MAX)', 'max')
        self.quality.addItem('FLAC CD Lossless: 16-bit / 44,1 kHz (HIGH)', 'high')
        self.quality.addItem('AAC Alta Qualidade: 320 kbps (NORMAL)', 'normal')
        self.quality.addItem('⌚ MP3 Relógio / Universal (256 kbps • Huawei Fit 5)', 'mp3_watch')
        self.quality.setCurrentIndex(int(self.settings.value('qualityIndex', 0)))
        self.quality.currentIndexChanged.connect(lambda: self.settings.setValue('qualityIndex', self.quality.currentIndex()))
        q_grid.addWidget(self.quality, 0, 1)

        q_grid.addWidget(QLabel('Qualidade Spotify / Web:'), 1, 0)
        self.spotify_quality = QComboBox()
        for key, (_, _, label) in SPOTIFY_QUALITIES.items():
            self.spotify_quality.addItem(label, key)
        saved_spot = str(self.settings.value('spotifyQuality', 'm4a_raw'))
        self.spotify_quality.setCurrentIndex(max(0, self.spotify_quality.findData(saved_spot)))
        self.spotify_quality.currentIndexChanged.connect(lambda: self.settings.setValue('spotifyQuality', self.spotify_quality.currentData()))
        q_grid.addWidget(self.spotify_quality, 1, 1)

        q_grid.addWidget(QLabel('Velocidade & Paralelo:'), 2, 0)
        speed_policy_row = QHBoxLayout()
        self.download_threads = QComboBox()
        self.download_threads.addItem('8 conexões', 8)
        self.download_threads.addItem('12 conexões', 12)
        self.download_threads.addItem('4 conexões', 4)
        saved_threads = int(self.settings.value('downloadThreads', DEFAULT_THREADS))
        self.download_threads.setCurrentIndex(max(0, self.download_threads.findData(saved_threads)))
        self.download_threads.currentIndexChanged.connect(lambda: self.settings.setValue('downloadThreads', self.download_threads.currentData()))
        speed_policy_row.addWidget(self.download_threads)

        self.concurrent_combo = QComboBox()
        for n in (1, 2, 3, 4):
            self.concurrent_combo.addItem(f'{n} paralelo(s)', n)
        saved_conc = int(self.settings.value('maxConcurrentJobs', 2))
        self.concurrent_combo.setCurrentIndex(max(0, self.concurrent_combo.findData(saved_conc)))
        self.concurrent_combo.currentIndexChanged.connect(lambda: self.settings.setValue('maxConcurrentJobs', self.concurrent_combo.currentData()))
        speed_policy_row.addWidget(self.concurrent_combo, stretch=1)
        q_grid.addLayout(speed_policy_row, 2, 1)

        q_grid.addWidget(QLabel('Modo de qualidade:'), 3, 0)
        self.download_policy = QComboBox()
        self.download_policy.addItem('Automático (FLAC + HQ)', 'auto')
        self.download_policy.addItem('Somente FLAC', 'flac')
        self.download_policy.setCurrentIndex(max(0, self.download_policy.findData(str(self.settings.value('downloadPolicy', 'auto')))))
        self.download_policy.currentIndexChanged.connect(lambda: self.settings.setValue('downloadPolicy', self.download_policy.currentData()))
        q_grid.addWidget(self.download_policy, 3, 1)

        q_grid.addWidget(QLabel('Nome dos arquivos:'), 4, 0)
        self.rename_preset_combo = QComboBox()
        for key, label in RENAME_PRESETS.items():
            self.rename_preset_combo.addItem(label, key)
        saved_preset = str(self.settings.value('renamePreset', 'flat_artist'))
        self.rename_preset_combo.setCurrentIndex(max(0, self.rename_preset_combo.findData(saved_preset)))
        self.rename_preset_combo.currentIndexChanged.connect(lambda: self.settings.setValue('renamePreset', self.rename_preset_combo.currentData()))
        q_grid.addWidget(self.rename_preset_combo, 4, 1)
        c.addLayout(q_grid)

        self.flat_download_chk = QCheckBox('Pasta única p/ celular (DOWNLOAD FEITO data/hora)')
        self.flat_download_chk.setToolTip('Salva todas as músicas soltas em uma única pasta DOWNLOAD FEITO DD-MM-AAAA HH-MM-SS com capa e metadados.')
        self.flat_download_chk.setChecked(self.settings.value('flatDownloadFolder', 'true') == 'true')
        self.flat_download_chk.toggled.connect(lambda ch: self.settings.setValue('flatDownloadFolder', 'true' if ch else 'false'))
        c.addWidget(self.flat_download_chk)

        self.skip_existing_chk = QCheckBox('Retomar sem duplicar (pular já baixadas)')
        self.skip_existing_chk.setChecked(self.settings.value('skipDuplicates', 'true') == 'true')
        self.skip_existing_chk.toggled.connect(lambda ch: self.settings.setValue('skipDuplicates', 'true' if ch else 'false'))
        c.addWidget(self.skip_existing_chk)

        self.fallback_404_chk = QCheckBox('Se faixa TIDAL der 404, buscar alternativa em Alta Qualidade')
        self.fallback_404_chk.setChecked(self.settings.value('fallback404', 'true') == 'true')
        self.fallback_404_chk.toggled.connect(lambda ch: self.settings.setValue('fallback404', 'true' if ch else 'false'))
        c.addWidget(self.fallback_404_chk)

        self.spotify_to_tidal_chk = QCheckBox('💎 Converter Spotify → TIDAL FLAC (ISRC) automaticamente (requer Token TIDAL)')
        self.spotify_to_tidal_chk.setToolTip(
            'Lê as faixas da playlist Spotify e busca o equivalente lossless no TIDAL (requer assinatura/Token TIDAL ativo).'
        )
        self.spotify_to_tidal_chk.setChecked(self.settings.value('spotifyToTidalFlac', 'false') == 'true')
        self.spotify_to_tidal_chk.toggled.connect(lambda ch: self.settings.setValue('spotifyToTidalFlac', 'true' if ch else 'false'))
        c.addWidget(self.spotify_to_tidal_chk)

        self.suggest_similar_chk = QCheckBox('✨ Sugerir músicas e artistas parecidos (curadoria TIDAL) antes de baixar')
        self.suggest_similar_chk.setChecked(self.settings.value('suggestSimilarTracks', 'true') == 'true')
        self.suggest_similar_chk.toggled.connect(lambda ch: self.settings.setValue('suggestSimilarTracks', 'true' if ch else 'false'))
        c.addWidget(self.suggest_similar_chk)

        opt_row = QHBoxLayout()
        self.preview_btn = QPushButton('🔍 Ver Faixas / Selecionar')
        self.preview_btn.clicked.connect(self.open_playlist_preview)
        opt_row.addWidget(self.preview_btn)
        opt_row.addStretch()
        self.download_btn = QPushButton('⬇ Adicionar à Fila e Baixar')
        self.download_btn.setObjectName('primary')
        self.download_btn.clicked.connect(self.add_jobs)
        opt_row.addWidget(self.download_btn)
        c.addLayout(opt_row)

        # Live Queue + Log
        q = self._card(layout)
        hdr = QHBoxLayout()
        hdr.addWidget(QLabel('<b>Fila de downloads ao vivo</b>'))
        hdr.addStretch()
        self.pause_btn = QPushButton('⏸ Pausar Fila')
        self.pause_btn.clicked.connect(self.toggle_pause_queue)
        hdr.addWidget(self.pause_btn)
        self.cancel_btn = QPushButton('✖ Cancelar Agora')
        self.cancel_btn.clicked.connect(self.cancel)
        hdr.addWidget(self.cancel_btn)
        self.clear_queue_btn = QPushButton('🗑 Limpar Fila')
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
        b_open = QPushButton('Abrir Pasta')
        b_open.setObjectName('primary')
        b_open.clicked.connect(self._open_selected_history_folder)
        top.addWidget(b_open)
        b_view = QPushButton('Ver Músicas')
        b_view.clicked.connect(self._view_selected_history_tracks)
        top.addWidget(b_view)
        b_retry = QPushButton('↻ Rebaixar Falhas')
        b_retry.clicked.connect(self._retry_selected_history_failures)
        top.addWidget(b_retry)
        b_clear = QPushButton('Limpar')
        b_clear.clicked.connect(self._clear_history_clicked)
        top.addWidget(b_clear)
        layout.addLayout(top)

        filt = QHBoxLayout()
        self.hist_search = QLineEdit()
        self.hist_search.setPlaceholderText('Filtrar por música, playlist, origem ou pasta...')
        self.hist_search.textChanged.connect(self._apply_history_filter)
        filt.addWidget(self.hist_search, stretch=1)
        self.hist_status_filter = QComboBox()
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
        layout.setSpacing(9)

        top = QHBoxLayout()
        title = QLabel('Músicas Baixadas')
        title.setObjectName('headline')
        top.addWidget(title)
        top.addStretch()
        self.lib_folder_combo = QComboBox()
        self.lib_folder_combo.currentIndexChanged.connect(self.scan_library)
        top.addWidget(self.lib_folder_combo, stretch=1)
        scan = QPushButton('↻ Atualizar')
        scan.setObjectName('primary')
        scan.clicked.connect(self.scan_library)
        top.addWidget(scan)
        layout.addLayout(top)

        act_bar = QGridLayout()
        act_bar.setSpacing(6)
        b_spec = QPushButton('🔬 Checar FLAC Falso')
        b_spec.clicked.connect(self.run_spectral_audit)
        b_comp = QPushButton('📱 Compactar (Opus)')
        b_comp.clicked.connect(self.export_compact_for_phone)
        b_watch = QPushButton('⌚ Converter p/ Relógio (MP3)')
        b_watch.setToolTip('Converter faixas para MP3 256 kbps compatível com Huawei Watch Fit 5 e qualquer aparelho')
        b_watch.clicked.connect(self.export_watch_mp3)
        b_send = QPushButton('📲 Enviar Celular/USB (S25/MTP)')
        b_send.clicked.connect(self.send_to_phone_or_usb)
        b_open = QPushButton('Abrir Pasta')
        b_open.clicked.connect(self._open_library_selected_folder)
        act_bar.addWidget(b_spec, 0, 0)
        act_bar.addWidget(b_comp, 0, 1)
        act_bar.addWidget(b_watch, 0, 2)
        act_bar.addWidget(b_send, 1, 0, 1, 2)
        act_bar.addWidget(b_open, 1, 2)
        layout.addLayout(act_bar)

        self.lib_art_banner = QFrame()
        self.lib_art_banner.setObjectName('card')
        self.lib_art_banner.setFixedHeight(88)
        self.lib_art_banner.setStyleSheet('QFrame#card { background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #112a30, stop:1 #0d0d11); border:1px solid #1e3f47; border-radius:10px; }')
        bl = QHBoxLayout(self.lib_art_banner)
        bl.setContentsMargins(10, 8, 12, 8)
        bl.setSpacing(12)
        self.lib_banner_cover = QLabel('♫')
        self.lib_banner_cover.setFixedSize(70, 70)
        self.lib_banner_cover.setAlignment(Qt.AlignCenter)
        self.lib_banner_cover.setStyleSheet('background:#141419; border:1px solid #262630; border-radius:8px; color:#00e5ff; font-size:26px;')
        bl.addWidget(self.lib_banner_cover)
        bt = QVBoxLayout()
        bt.setSpacing(2)
        self.lib_banner_title = QLabel('Selecione uma música para ver capa e detalhes')
        self.lib_banner_title.setStyleSheet('font-size:15px; font-weight:800; color:#ffffff;')
        self.lib_banner_sub = QLabel('Modo TIDAL Offline / Poweramp pronto')
        self.lib_banner_sub.setObjectName('sub')
        bt.addStretch()
        bt.addWidget(self.lib_banner_title)
        bt.addWidget(self.lib_banner_sub)
        bt.addStretch()
        bl.addLayout(bt, stretch=1)
        layout.addWidget(self.lib_art_banner)

        self.lib_summary = QLabel('Selecione uma pasta ou clique em Atualizar para auditar formato, bits/kHz, espectro e capas.')
        self.lib_summary.setObjectName('sub')
        layout.addWidget(self.lib_summary)

        self.lib_table = QTableWidget(0, 7)
        self.lib_table.setHorizontalHeaderLabels(['Título', 'Artista', 'Formato', 'Qualidade Real', 'Espectro', 'Capa', 'Tamanho'])
        self.lib_table.verticalHeader().setVisible(False)
        self.lib_table.setAlternatingRowColors(True)
        self.lib_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.lib_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.lib_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.lib_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.lib_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.lib_table.itemSelectionChanged.connect(self._on_library_selection_changed)
        self.lib_table.doubleClicked.connect(self._play_selected_track)
        layout.addWidget(self.lib_table, stretch=1)

        # Integrated Mini Player
        pcard = QFrame()
        pcard.setObjectName('card')
        pl = QHBoxLayout(pcard)
        pl.setContentsMargins(10, 8, 10, 8)
        pl.setSpacing(8)
        self.play_btn = QPushButton('▶')
        self.play_btn.setObjectName('primary')
        self.play_btn.setFixedWidth(40)
        self.play_btn.clicked.connect(self._toggle_play_pause)
        stop_btn = QPushButton('⏹')
        stop_btn.setFixedWidth(40)
        stop_btn.clicked.connect(self.player.stop)
        self.player_track_lbl = QLabel('Player: duplo clique em uma faixa para ouvir')
        self.player_track_lbl.setObjectName('sub')
        self.player_slider = QSlider(Qt.Horizontal)
        self.player_slider.setRange(0, 0)
        self.player_slider.sliderMoved.connect(self.player.setPosition)
        self.player_time_lbl = QLabel('00:00')
        self.player_time_lbl.setObjectName('sub')
        pl.addWidget(self.play_btn)
        pl.addWidget(stop_btn)
        pl.addWidget(self.player_track_lbl, stretch=1)
        pl.addWidget(self.player_slider, stretch=1)
        pl.addWidget(self.player_time_lbl)
        layout.addWidget(pcard)

        self.player.positionChanged.connect(self._on_player_pos)
        self.player.durationChanged.connect(self._on_player_dur)
        self.player.playbackStateChanged.connect(self._on_player_state)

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
        browse = QPushButton('Escolher...')
        browse.clicked.connect(self.select_folder)
        out.addWidget(browse)
        box.addLayout(out)

        self.covers = QCheckBox('Incorporar capa do álbum (1280px) e metadados completos')
        self.covers.setChecked(self.settings.value('covers', 'true') == 'true')
        box.addWidget(self.covers)

        self.replaygain_chk = QCheckBox('Aplicar ReplayGain (nivelar volume)')
        self.replaygain_chk.setChecked(self.settings.value('applyReplayGain', 'false') == 'true')
        box.addWidget(self.replaygain_chk)

        self.lrc_chk = QCheckBox('Exportar letras (.lrc) quando disponível')
        self.lrc_chk.setChecked(self.settings.value('extractLrc', 'false') == 'true')
        box.addWidget(self.lrc_chk)

        self.compact_copy_chk = QCheckBox('Gerar cópia compacta p/ celular (Opus 160k)')
        self.compact_copy_chk.setChecked(self.settings.value('autoCompactCopy', 'false') == 'true')
        box.addWidget(self.compact_copy_chk)

        save = QPushButton('Salvar configurações')
        save.setObjectName('primary')
        save.clicked.connect(self.save_settings)
        box.addWidget(save)

        acc = self._card(layout)
        acc.addWidget(QLabel('<b>Conta TIDAL & Ferramentas</b>'))
        login = QPushButton('Configurar Token / Login TIDAL (FLAC)')
        login.clicked.connect(self.tidal_login)
        acc.addWidget(login)
        test = QPushButton('Verificar ferramentas instaladas')
        test.clicked.connect(self._refresh_deps)
        acc.addWidget(test)
        self.deps_label = QLabel('Verificando ferramentas...')
        self.deps_label.setWordWrap(True)
        self.deps_label.setObjectName('sub')
        acc.addWidget(self.deps_label)

        layout.addStretch()
        scroll.setWidget(page)
        self.stack.addWidget(scroll)

    def _make_explore(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        hdr_row = QHBoxLayout()
        hdr = QLabel('Explorar TIDAL (Streaming Online + Curadoria)')
        hdr.setObjectName('headline')
        hdr_row.addWidget(hdr)
        hdr_row.addStretch()
        b_my_pl = QPushButton('🔄 Atualizar Minhas Playlists')
        b_my_pl.clicked.connect(self._load_sidebar_tidal_playlists)
        hdr_row.addWidget(b_my_pl)
        layout.addLayout(hdr_row)

        srow = QHBoxLayout()
        self.explore_search_input = QLineEdit()
        self.explore_search_input.setPlaceholderText('Buscar músicas, artistas ou álbuns no TIDAL...')
        self.explore_search_input.returnPressed.connect(self.explore_search_tidal)
        srow.addWidget(self.explore_search_input, stretch=1)
        b_go = QPushButton('🔍 Buscar no TIDAL')
        b_go.setObjectName('primary')
        b_go.clicked.connect(self.explore_search_tidal)
        srow.addWidget(b_go)
        layout.addLayout(srow)

        chips_row = QHBoxLayout()
        chips_row.setSpacing(6)
        for label in ('Rock e Indie', 'Pop', 'Hip-Hop', 'Dance & Eletrônica', 'Jazz', 'Metal', '90s', '2000s', '2010s'):
            ch = QPushButton(label)
            ch.setObjectName('chip')
            ch.clicked.connect(lambda _=False, q=label: (self.explore_search_input.setText(q), self.explore_search_tidal()))
            chips_row.addWidget(ch)
        chips_row.addStretch()
        layout.addLayout(chips_row)

        self.explore_status_lbl = QLabel('Conecte seu Token TIDAL para explorar playlists, ouvir online e gerar recomendações.')
        self.explore_status_lbl.setObjectName('sub')
        layout.addWidget(self.explore_status_lbl)

        self.explore_table = QTableWidget(0, 5)
        self.explore_table.setHorizontalHeaderLabels(['✓', 'Faixa', 'Artista', 'Álbum', 'Qualidade'])
        self.explore_table.verticalHeader().setVisible(False)
        self.explore_table.setAlternatingRowColors(True)
        self.explore_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.explore_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.explore_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.explore_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.explore_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Interactive)
        self.explore_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.explore_table.doubleClicked.connect(self.explore_play_selected)
        layout.addWidget(self.explore_table, stretch=1)

        foot = QHBoxLayout()
        b_play = QPushButton('▶ Ouvir Online')
        b_play.clicked.connect(self.explore_play_selected)
        b_sim = QPushButton('✨ Ver Semelhantes (Rádio TIDAL)')
        b_sim.clicked.connect(self.explore_similar_selected)
        b_dl = QPushButton('⬇ Baixar Selecionadas (FLAC)')
        b_dl.setObjectName('primary')
        b_dl.clicked.connect(self.explore_download_selected)
        foot.addWidget(b_play)
        foot.addWidget(b_sim)
        foot.addStretch()
        foot.addWidget(b_dl)
        layout.addLayout(foot)

        self.stack.addWidget(page)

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
        val = self.concurrent_combo.currentData() if hasattr(self, 'concurrent_combo') else 2
        return max(1, min(int(val or 2), 4))

    def _rename_preset(self) -> str:
        if hasattr(self, 'rename_preset_combo'):
            return str(self.rename_preset_combo.currentData() or 'flat_artist')
        return 'flat_artist' if self._is_flat_download() else 'organized'

    def _run_bg(self, fn, on_done):
        job = BgWorker(fn, self)
        self.bg_workers.add(job)
        job.done.connect(on_done)
        job.finished.connect(lambda: (self.bg_workers.discard(job), job.deleteLater()))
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

    def _refresh_deps(self):
        tiddl_bin = executable('tiddl')
        spotdl_bin = executable('spotdl')
        ytdlp_bin = executable('yt-dlp')
        ffmpeg_bin = executable('ffmpeg')
        info = refresh_tidal_token_if_needed(music_dir=self.base)
        logged = bool(info.get('connected'))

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
            self.dl_tidal_label.setObjectName(pill_obj)
            self.dl_tidal_label.style().unpolish(self.dl_tidal_label)
            self.dl_tidal_label.style().polish(self.dl_tidal_label)
        if hasattr(self, 'top_tidal_btn'):
            self.top_tidal_btn.setText(top_txt)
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
            self._load_sidebar_tidal_playlists()
        elif hasattr(self, 'sidebar_playlists_list'):
            self.sidebar_playlists_list.clear()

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
                    self._pending_tidal_batch = {'key': tidal_urls[0], 'title': btitle, 'urls': tidal_urls}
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
            invalid = []
            valid_items = []
            skipped = 0
            for raw in dict.fromkeys(raw_links):
                if pending_batch and raw == pending_batch.get('key'):
                    b_urls = list(pending_batch['urls'])
                    if skip_dupes:
                        filtered = []
                        for bu in b_urls:
                            if self.download_cache.has_valid(f'TIDAL:{bu}'):
                                skipped += 1
                            else:
                                filtered.append(bu)
                        b_urls = filtered
                    if not b_urls:
                        continue
                    disp = f"{pending_batch['title']} ({len(b_urls)} faixas)"
                    valid_items.append(('TIDAL', b_urls[0], disp, {'urls': b_urls, 'title': pending_batch['title']}))
                    continue
                if pending_web_batch and raw == pending_web_batch.get('key'):
                    w_tracks = list(pending_web_batch.get('tracks') or [])
                    w_svc = pending_web_batch.get('svc') or 'Spotify'
                    w_title = pending_web_batch.get('title') or w_svc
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
        if threading.current_thread() is not threading.main_thread():
            self._log_queue.put(str(msg))
            return
        self.log.appendPlainText(str(msg))

    def open_logs_folder(self):
        d = app_data()
        d.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(d)))

    def _enqueue_log(self, msg: str):
        self._log_queue.put(str(msg))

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
            self.bottom_pause_btn.setText('▶ Retomar' if paused else '⏸ Pausar')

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
        if hasattr(self, 'right_queue_summary'):
            running = len(self.active_jobs)
            st = ' (PAUSADO)' if self.pause_event.is_set() else ''
            self.right_queue_summary.setText(
                f'Em execução: {running}/{self._max_concurrent_jobs()} • Na fila: {len(self.queue)} • {self._current_threads()} conexões{st}'
            )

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
                program = executable(bin_name) or ''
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
                cfg = {
                    'svc': svc,
                    'url': url,
                    'batch_urls': batch_meta.get('urls') if batch_meta else None,
                    'batch_tracks': batch_meta.get('tracks') if batch_meta else None,
                    'batch_title': batch_meta.get('title', '') if batch_meta else '',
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
            self._status(row, lbl)
        elif spd:
            self._status(row, spd)
        if tr:
            self.bottom_title.setText(f'{self.active_jobs[row]["svc"]}: {tr}')

    def _on_worker_finished(self, row: int, res: dict):
        job = self.active_jobs.pop(row, None)
        if job and job.get('worker'):
            self._finishing_workers.add(job['worker'])

        exit_code = int(res.get('exit_code', 0))
        cancelled = bool(res.get('cancelled'))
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

        if recent:
            self.last_download_dir = target_dir
            self.open_last_btn.setEnabled(True)
            self.open_last_btn.setToolTip(str(target_dir))
            if audits:
                _, fmt, qual, has_cov = audits[-1]
                self.right_track_title.setText(f'{len(recent)} faixa(s) em {target_dir.name}')
                self.right_track_meta.setText(f'{svc} • {fmt} • Capa: {has_cov}\n{qual}\n{target_dir}')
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
        if not self.queue and not self.active_jobs:
            self.refresh_history()
            self._refresh_deps()
        self._update_queue_summary()

        if not self.active_jobs:
            self.progress.setValue(100 if (recent and not cancelled) else 0)
            self.bottom_progress.setValue(100 if (recent and not cancelled) else 0)
            if cancelled:
                self.bottom_title.setText('Download cancelado')
            elif exit_code != 0 and not recent:
                self.bottom_title.setText(f'Falha no download ({status_txt})')
        self._start_next()

    def cancel(self):
        self.pause_event.clear()
        self._sync_pause_buttons()
        cleared = len(self.queue)
        self.queue.clear()
        if self.active_jobs or cleared:
            self._log(f'✖ Cancelamento imediato ({len(self.active_jobs)} ativa(s), {cleared} na fila removida(s))...')
            self.bottom_title.setText('Cancelando downloads...')
            for r, job in list(self.active_jobs.items()):
                job['cancel'].set()
                self._status(r, 'Cancelando...')
                w = job.get('worker')
                if w is not None:
                    threading.Thread(target=w.abort_process_tree, daemon=True).start()
        else:
            self._log('Não há processo em execução.')
        self._update_queue_summary()

    def clear_queue_table(self):
        self.queue.clear()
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

    def scan_library(self):
        if not hasattr(self, 'lib_table'):
            return
        folder_str = self.lib_folder_combo.currentData() if hasattr(self, 'lib_folder_combo') else str(self.base)
        target = Path(folder_str or str(self.base))
        self.scan_rows.clear()
        self.lib_table.setRowCount(0)
        if not target.exists():
            self.lib_summary.setText('Pasta ainda não existe.')
            return
        files = sorted(
            (p for p in target.rglob('*') if p.is_file() and p.suffix.lower() in AUDIO_DOWNLOAD_EXTS and not p.name.startswith('.')),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        flac_count = 0
        cov_count = 0
        for p in files[:5000]:
            try:
                title, fmt, qual, cov = flac_audit(p)
            except Exception:
                title, fmt, qual, cov = p.stem, p.suffix[1:].upper(), 'Não lido', 'Não'
            art, _ = track_artist_album(p)
            size_mb = f'{p.stat().st_size / (1024 * 1024):.1f} MB'
            if fmt == 'FLAC':
                flac_count += 1
            if cov == 'Sim':
                cov_count += 1
            self.scan_rows.append((title, art, fmt, qual, cov, size_mb, str(p)))
            r = self.lib_table.rowCount()
            self.lib_table.insertRow(r)
            for c, val in enumerate([title, art or '—', fmt, qual, '—', cov, size_mb]):
                item = QTableWidgetItem(val)
                item.setData(Qt.UserRole, str(p))
                self.lib_table.setItem(r, c, item)
        self.lib_summary.setText(f'{len(self.scan_rows)} música(s) em {target.name}  •  {flac_count} FLAC  •  {cov_count} com capa (duplo clique toca no player)')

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

    def _maybe_offer_similar_tracks(self, valid_items: list, batch_dir: Path | None, flat_mode: bool, preset: str, q_label: str):
        """Fetch curated TIDAL similar tracks for queued playlists and ask user if they want to add them."""
        tinfo = read_tidal_token_info()
        if not tinfo.get('connected'):
            return
        tok, cc = tinfo.get('token', ''), tinfo.get('country_code', 'BR')
        seeds: list[dict] = []
        for svc, data, _disp, meta in valid_items:
            if meta and meta.get('urls'):
                seeds.extend({'url': u, 'title': u} for u in meta['urls'][:6])
            elif meta and meta.get('tracks'):
                seeds.extend(meta['tracks'][:6])
            elif '/playlist/' in data or '/album/' in data:
                try:
                    prev = fetch_playlist_preview(data, tidal_token=tok, country_code=cc)
                    seeds.extend((prev.get('tracks') or [])[:6])
                except Exception:
                    pass
            elif '/track/' in data:
                seeds.append({'url': data, 'title': data})
        if not seeds:
            return
        try:
            suggestions = fetch_similar_tracks_for_seeds(seeds[:8], tok, country_code=cc, limit=15)
        except Exception:
            suggestions = []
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
                it = QListWidgetItem(f'♫ {pl["title"]}  ({pl["tracks_count"]})')
                it.setData(Qt.UserRole, pl)
                self.sidebar_playlists_list.addItem(it)

        self._run_bg(task, done)

    def _on_sidebar_playlist_clicked(self, item: QListWidgetItem):
        pl = item.data(Qt.UserRole) or {}
        if not pl.get('url'):
            return
        self._switch(TAB_EXPLORE)
        self.explore_status_lbl.setText(f'Carregando playlist "{pl["title"]}" do TIDAL...')
        info = read_tidal_token_info()
        tok, cc = info.get('token', ''), info.get('country_code', 'BR')

        def task():
            return fetch_playlist_preview(pl['url'], tidal_token=tok, country_code=cc)

        def done(data, err):
            if err or not data:
                self.explore_status_lbl.setText('Erro ao carregar playlist: ' + str(err))
                return
            tracks = data.get('tracks') or []
            self._populate_explore_table(tracks)
            self.explore_status_lbl.setText(f'{pl["title"]} • {len(tracks)} faixa(s) carregadas do TIDAL')

        self._run_bg(task, done)

    def _populate_explore_table(self, tracks: list[dict]):
        if not hasattr(self, 'explore_table'):
            return
        self.explore_table.setUpdatesEnabled(False)
        try:
            self.explore_table.setRowCount(0)
            for tr in tracks:
                r = self.explore_table.rowCount()
                self.explore_table.insertRow(r)
                chk = QTableWidgetItem()
                chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                chk.setCheckState(Qt.Checked)
                chk.setData(Qt.UserRole, tr)
                self.explore_table.setItem(r, 0, chk)
                self.explore_table.setItem(r, 1, QTableWidgetItem(str(tr.get('title') or '')))
                self.explore_table.setItem(r, 2, QTableWidgetItem(str(tr.get('artist') or '')))
                self.explore_table.setItem(r, 3, QTableWidgetItem(str(tr.get('album') or '')))
                self.explore_table.setItem(r, 4, QTableWidgetItem(str(tr.get('quality') or 'LOSSLESS')))
        finally:
            self.explore_table.setUpdatesEnabled(True)

    def explore_search_tidal(self):
        q = self.explore_search_input.text().strip()
        if not q:
            return
        info = read_tidal_token_info()
        tok, cc = info.get('token', ''), info.get('country_code', 'BR')
        if not tok:
            QMessageBox.information(self, APP, 'Conecte seu Token TIDAL primeiro para buscar e ouvir online.')
            return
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
                out.append({
                    'index': idx,
                    'id': str(tid),
                    'title': str(tr.get('title') or ''),
                    'artist': art_n,
                    'album': str(alb.get('title') or ''),
                    'duration_s': int(tr.get('duration') or 0),
                    'quality': str(tr.get('audioQuality') or 'LOSSLESS'),
                    'url': f'https://tidal.com/track/{tid}',
                })
            return out

        def done(tracks, err):
            if err or tracks is None:
                self.explore_status_lbl.setText('Erro na busca TIDAL: ' + str(err))
                return
            self._populate_explore_table(tracks)
            self.explore_status_lbl.setText(f'{len(tracks)} faixa(s) encontradas no TIDAL para "{q}"')

        self._run_bg(task, done)

    def explore_play_selected(self):
        r = self.explore_table.currentRow()
        if r < 0:
            return
        it = self.explore_table.item(r, 0)
        tr = (it.data(Qt.UserRole) or {}) if it else {}
        u = str(tr.get('url') or '')
        tid = u.rstrip('/').split('/')[-1].split('?')[0]
        if not tid.isdigit():
            return
        info = read_tidal_token_info()
        tok, cc = info.get('token', ''), info.get('country_code', 'BR')
        if not tok:
            return
        title_disp = f"{tr.get('artist', '')} - {tr.get('title', '')}".strip(' -')
        self.explore_status_lbl.setText(f'Conectando stream online: {title_disp}...')

        def task():
            return fetch_tidal_online_stream_url(tid, tok, cc, quality='HIGH')

        def done(res, err):
            if err or not res:
                self.explore_status_lbl.setText('Stream indisponível: ' + str(err))
                return
            stream_url, aq = res
            self.player.setSource(QUrl(stream_url))
            self.player.play()
            self.player_track_lbl.setText(f'Online: {title_disp}')
            self.bottom_title.setText(title_disp)
            self.bottom_sub.setText(f'Streaming TIDAL Online • {aq}')
            if hasattr(self, 'bottom_quality_pill'):
                self.bottom_quality_pill.setText(aq)
            self.explore_status_lbl.setText(f'▶ Tocando online: {title_disp} ({aq})')

        self._run_bg(task, done)

    def explore_similar_selected(self):
        r = self.explore_table.currentRow()
        it = self.explore_table.item(r, 0) if r >= 0 else None
        if not it:
            QMessageBox.information(self, APP, 'Selecione uma música na lista para buscar semelhantes.')
            return
        tr = it.data(Qt.UserRole) or {}
        info = read_tidal_token_info()
        tok, cc = info.get('token', ''), info.get('country_code', 'BR')
        if not tok:
            return
        self.explore_status_lbl.setText('Gerando rádio de músicas semelhantes no TIDAL...')

        def task():
            return fetch_similar_tracks_for_seeds([tr], tok, country_code=cc, limit=25)

        def done(res, err):
            if err or not res:
                self.explore_status_lbl.setText('Sem recomendações no momento.')
                return
            self._populate_explore_table(res)
            self.explore_status_lbl.setText(f'✨ {len(res)} músicas semelhantes recomendadas pelo TIDAL!')

        self._run_bg(task, done)

    def explore_download_selected(self):
        urls = []
        for r in range(self.explore_table.rowCount()):
            it = self.explore_table.item(r, 0)
            if it and it.checkState() == Qt.Checked:
                tr = it.data(Qt.UserRole) or {}
                if tr.get('url'):
                    urls.append(str(tr['url']))
        if not urls:
            QMessageBox.information(self, APP, 'Marque ao menos uma faixa para baixar.')
            return
        self._pending_tidal_batch = {'key': urls[0], 'title': 'Explorar TIDAL', 'urls': urls}
        self._queued_display_names = {urls[0]: f'Explorar TIDAL ({len(urls)} faixas)'}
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
                    self.settings.setValue('lastDeviceDir', dlg.chosen_fs_dir)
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

    def _update_cover_visuals(self, filepath: Path, title: str = '', artist: str = '', meta_line: str = ''):
        cov_bytes = extract_embedded_cover_bytes(filepath)
        pix = QPixmap()
        if cov_bytes:
            pix.loadFromData(cov_bytes)
        if not pix.isNull():
            # Sample average color for TIDAL-style tinted background in Músicas Baixadas
            img = pix.toImage().scaled(8, 8, Qt.IgnoreAspectRatio, Qt.FastTransformation)
            r_sum = g_sum = b_sum = 0
            for y in range(8):
                for x in range(8):
                    col = img.pixelColor(x, y)
                    r_sum += col.red()
                    g_sum += col.green()
                    b_sum += col.blue()
            r_bg = max(12, min(72, (r_sum // 64) // 2))
            g_bg = max(14, min(72, (g_sum // 64) // 2))
            b_bg = max(18, min(78, (b_sum // 64) // 2))
            if hasattr(self, 'lib_art_banner'):
                self.lib_art_banner.setStyleSheet(
                    f'QFrame#card {{ background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 rgb({r_bg},{g_bg},{b_bg}), stop:1 #0b0b0f); border:1px solid rgba(255,255,255,0.14); border-radius:10px; }}'
                )
            if hasattr(self, 'lib_banner_cover'):
                self.lib_banner_cover.setPixmap(pix.scaled(70, 70, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))
            if hasattr(self, 'art_cover_lbl'):
                self.art_cover_lbl.setPixmap(pix.scaled(152, 152, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            if hasattr(self, 'bottom_art_thumb'):
                self.bottom_art_thumb.setPixmap(pix.scaled(42, 42, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))
        else:
            if hasattr(self, 'lib_banner_cover'):
                self.lib_banner_cover.setPixmap(QPixmap())
                self.lib_banner_cover.setText('♫')
            if hasattr(self, 'art_cover_lbl'):
                self.art_cover_lbl.setPixmap(QPixmap())
                self.art_cover_lbl.setText('♦')
            if hasattr(self, 'bottom_art_thumb'):
                self.bottom_art_thumb.setPixmap(QPixmap())
                self.bottom_art_thumb.setText('♦')

        if hasattr(self, 'lib_banner_title') and title:
            self.lib_banner_title.setText(f'{title}' + (f'  •  {artist}' if artist and artist != '—' else ''))
        if hasattr(self, 'lib_banner_sub') and meta_line:
            self.lib_banner_sub.setText(meta_line)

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
        self._update_cover_visuals(p, title=title, artist=artist, meta_line=f'{fmt} • {qual} • {size}')

    def _play_library_row(self, r: int):
        if r < 0 or r >= self.lib_table.rowCount():
            return
        self.lib_table.selectRow(r)
        it = self.lib_table.item(r, 0)
        path_str = it.data(Qt.UserRole) if it else ''
        if not path_str or not Path(path_str).is_file():
            return
        p = Path(path_str)
        artist = self.lib_table.item(r, 1).text() if self.lib_table.item(r, 1) else ''
        fmt = self.lib_table.item(r, 2).text() if self.lib_table.item(r, 2) else ''
        qual = self.lib_table.item(r, 3).text() if self.lib_table.item(r, 3) else ''
        self.player.setSource(QUrl.fromLocalFile(path_str))
        self.player.play()
        disp = f'{artist} - {it.text()}' if artist and artist != '—' else it.text()
        self.player_track_lbl.setText(f'Tocando: {disp}')
        self.bottom_title.setText(it.text())
        self.bottom_sub.setText(artist if artist and artist != '—' else p.parent.name)
        if hasattr(self, 'bottom_quality_pill'):
            self.bottom_quality_pill.setText(f'{fmt} {qual}'.strip())
        self._update_cover_visuals(p, title=it.text(), artist=artist, meta_line=f'Tocando agora • {fmt} • {qual}')

    def _play_selected_track(self):
        self._play_library_row(self.lib_table.currentRow())

    def _play_next_track(self):
        if not hasattr(self, 'lib_table') or self.lib_table.rowCount() == 0:
            return
        cur = self.lib_table.currentRow()
        nxt = (cur + 1) % self.lib_table.rowCount()
        self._play_library_row(nxt)

    def _play_prev_track(self):
        if not hasattr(self, 'lib_table') or self.lib_table.rowCount() == 0:
            return
        cur = self.lib_table.currentRow()
        prv = (cur - 1) % self.lib_table.rowCount()
        self._play_library_row(prv)

    def _toggle_play_pause(self):
        if self.player.playbackState() == QMediaPlayer.PlayingState:
            self.player.pause()
        elif self.player.source().isValid():
            self.player.play()
        else:
            self._play_selected_track()

    def _on_player_pos(self, pos_ms: int):
        if not self.player_slider.isSliderDown():
            self.player_slider.setValue(pos_ms)
        dur = max(0, self.player.duration())
        self.player_time_lbl.setText(f'{pos_ms // 60000:02d}:{(pos_ms // 1000) % 60:02d} / {dur // 60000:02d}:{(dur // 1000) % 60:02d}')

    def _on_player_dur(self, dur_ms: int):
        self.player_slider.setRange(0, max(0, dur_ms))

    def _on_player_state(self, state):
        icon = '⏸' if state == QMediaPlayer.PlayingState else '▶'
        self.play_btn.setText(icon)
        if hasattr(self, 'bottom_play_btn'):
            self.bottom_play_btn.setText(icon)

    def _open_library_selected_folder(self):
        folder_str = self.lib_folder_combo.currentData() if hasattr(self, 'lib_folder_combo') else str(self.base)
        p = Path(folder_str or str(self.base))
        if p.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))

    def showEvent(self, event):
        super().showEvent(event)
        if hasattr(self, '_media_filter') and QApplication.platformName() != 'offscreen':
            self._media_filter.register(int(self.winId()))

    def closeEvent(self, event):
        if hasattr(self, '_media_filter'):
            self._media_filter.unregister()
        self.shutting_down = True
        log_perf('APP_CLOSING', active=len(self.active_jobs), queued=len(self.queue))
        self.pause_event.clear()
        self.player.stop()
        for job in list(self.active_jobs.values()):
            if job.get('cancel'):
                job['cancel'].set()
            w = job.get('worker')
            if w is not None:
                w.abort_process_tree()
                w.wait(4000)
        for w in list(self._finishing_workers) + list(self.bg_workers):
            w.wait(4000)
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
        win._pending_tidal_batch = {'key': track_urls[0], 'title': p_title, 'urls': track_urls}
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
    win = MainWindow()
    if '--verify-frozen-tidal' in sys.argv:
        rc = _run_frozen_tidal_verification(qa, win)
        sys.exit(rc)
    win.show()
    sys.exit(qa.exec())


if __name__ == '__main__':
    main()
